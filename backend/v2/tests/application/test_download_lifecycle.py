from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import cast

import httpx
import pytest
from sqlalchemy import select, text

from aria2deck.application.downloads.broadcast import TaskBroadcast
from aria2deck.application.downloads.commands import DownloadCommandService
from aria2deck.application.downloads.follow import TorrentFollowService
from aria2deck.application.downloads.lifecycle import DownloadLifecycleService
from aria2deck.application.downloads.models import (
    ContentPreparation,
    DownloadObservation,
    ManifestEntry,
    ObservedFile,
    TaskProjection,
    UriDownloadInput,
)
from aria2deck.application.downloads.preflight import HttpPreflight
from aria2deck.application.downloads.projection import TaskProjector
from aria2deck.application.downloads.rpc_projection import slice_window, tell_status_payload
from aria2deck.application.library.commands import LibraryCommandService
from aria2deck.application.library.deletion import ContentDeletionWorker
from aria2deck.application.settings.rate_limit import RateLimiter
from aria2deck.application.system.connectivity import BackendConnectivity
from aria2deck.bootstrap import create_app
from aria2deck.domain.content import (
    ContentIdentity,
    ContentKind,
    canonical_storage_path,
    download_generation,
)
from aria2deck.domain.downloads import (
    ADMISSION_PAUSED,
    EXTERNAL_PAUSED,
    METADATA_ADMISSION_PAUSED,
    SELECTION_PAUSED,
    AttemptStatus,
    DownloadPreferences,
    FollowState,
    SubscriptionStatus,
    derive_planned_gid,
)
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import parse_torrent
from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.observations import InMemoryDownloadObservations
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.schema import (
    content_entries,
    content_objects,
    download_attempts,
    task_subscriptions,
    user_files,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.application.test_download_command_edges import _block_torrent_parse
from tests.download_fakes import (
    FakePreflightClient,
    FakeSubmissionBackend,
    FakeTrackers,
    make_torrent,
)

from .test_library_services import FakeClock

GID = "0123456789abcdef"
PAYLOAD_GID = "fedcba0987654321"


class LifecycleBackend(FakeSubmissionBackend):
    def __init__(self) -> None:
        super().__init__()
        self.snapshots: dict[str, DownloadObservation] = {}
        self.snapshot_errors: dict[str, DomainError] = {}
        self.snapshot_calls: list[str] = []
        self.unpause_calls: list[str] = []
        self.change_option_calls: list[tuple[str, dict[str, str]]] = []
        self.change_option_error: DomainError | None = None
        self.selection_operations: list[str] = []
        self.unpause_error: DomainError | None = None
        self.remove_calls: list[str] = []
        self.remove_error: DomainError | None = None
        self.live_gids: list[str] = []
        self.live_following: dict[str, tuple[str, ...]] = {}
        self.listen_error: DomainError | None = None
        self.listen_returns = False
        self.resume_status = "active"
        self.resume_missing = False
        self.version_calls = 0
        self.version_error: Exception | None = None
        self.version_hangs = False

    async def version(self) -> tuple[str, list[str]]:
        self.version_calls += 1
        if self.version_hangs:
            await asyncio.sleep(3600)
        if self.version_error is not None:
            raise self.version_error
        return "1.37.0", ["Async DNS"]

    async def snapshot(
        self, *, gid: str, attempt_id: int
    ) -> DownloadObservation | None:
        self.snapshot_calls.append(gid)
        if gid in self.snapshot_errors:
            raise self.snapshot_errors[gid]
        return self.snapshots.get(gid)

    async def change_option(self, *, gid: str, options: dict[str, str]) -> None:
        self.change_option_calls.append((gid, options))
        self.selection_operations.append("change_option")
        if self.change_option_error is not None:
            raise self.change_option_error

    async def unpause(self, *, gid: str) -> None:
        self.unpause_calls.append(gid)
        self.selection_operations.append("unpause")
        if self.unpause_error is not None:
            raise self.unpause_error
        current = self.snapshots.get(gid)
        if current is not None and current.status == "paused":
            if self.resume_missing:
                self.snapshots.pop(gid)
            else:
                self.snapshots[gid] = observation(
                    gid,
                    self.resume_status,
                    completed=(
                        current.total_length or 0
                        if self.resume_status == "complete"
                        else current.completed_length
                    ),
                    files=current.files,
                )

    async def remove_result(self, *, gid: str) -> None:
        self.remove_calls.append(gid)
        if self.remove_error is not None:
            raise self.remove_error

    async def list_live_gids(self) -> list[tuple[str, tuple[str, ...]]]:
        return [(gid, self.live_following.get(gid, ())) for gid in self.live_gids]

    async def listen(self, on_gid: Callable[[str], Awaitable[None]]) -> None:
        if self.listen_returns:
            return
        raise self.listen_error or DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")


def observation(
    gid: str = GID,
    status: str = "active",
    *,
    total: int | None = 3,
    completed: int = 0,
    followed_by: tuple[str, ...] = (),
    files: tuple[ObservedFile, ...] = (),
    error_code: str | None = None,
    error_message: str = "",
) -> DownloadObservation:
    return DownloadObservation(
        gid=gid,
        observed_at_ms=100,
        status=status,
        download_speed=9,
        upload_speed=2,
        peer_count=1,
        connection_count=1,
        total_length=total,
        completed_length=completed,
        followed_by=followed_by,
        files=files,
        error_code=error_code,
        error_message=error_message,
    )


def manifest_files(*entries: tuple[str, int]) -> tuple[ObservedFile, ...]:
    """构造 aria2 完成报告的 files：relpath 是 attempt 内相对路径，name 取 basename。"""
    return tuple(
        ObservedFile(path.rsplit("/", 1)[-1], size, size, True, path, index)
        for index, (path, size) in enumerate(entries, start=1)
    )


@dataclass
class Runtime:
    database: SQLiteDatabase
    lifecycle: DownloadLifecycleService
    backend: LifecycleBackend
    observations: InMemoryDownloadObservations
    store: DownloadContentStore
    connectivity: BackendConnectivity
    user_id: int
    attempt_id: int
    task_id: int
    root: Path


def make_lifecycle(
    runtime: Runtime, *, clock_ms: Callable[[], int] | None = None
) -> DownloadLifecycleService:
    return DownloadLifecycleService(
        uow_factory=lambda: SQLiteUnitOfWork(runtime.database),
        read_factory=lambda: SQLiteReadSession(runtime.database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        backend=runtime.backend,
        content_store=runtime.store,
        observations=runtime.observations,
        connectivity=runtime.connectivity,
        settings=lambda: SystemSettings(min_free_disk=0),
        clock_ms=clock_ms or (lambda: 100),
        jitter=lambda: 0.5,
    )


class RecordingFollowCommands:
    def __init__(self, inner: DownloadCommandService) -> None:
        self.inner = inner
        self.calls: list[dict[str, object]] = []
        self.results: list[object] = []
        self.error: DomainError | None = None
        self.before_create: Callable[[], Awaitable[None]] | None = None

    async def create_torrent(self, **kwargs: object):
        self.calls.append(kwargs)
        if self.before_create is not None:
            await self.before_create()
        if self.error is not None:
            raise self.error
        result = await self.inner.create_torrent(**kwargs)
        self.results.append(result)
        return result


class RecordingFollow:
    def __init__(self, inner: TorrentFollowService, commands: RecordingFollowCommands) -> None:
        self.inner = inner
        self.commands = commands
        self.kwargs: dict[str, object] = {}

    async def plan(self, **kwargs: object):
        self.kwargs = kwargs
        return await self.inner.plan(**kwargs)

    async def on_task_failed(self, *, attempt_id: int) -> None:
        await self.inner.on_task_failed(attempt_id=attempt_id)


def enable_follow(state: Runtime) -> RecordingFollow:
    def settings() -> SystemSettings:
        return SystemSettings(min_free_disk=0)
    commands = DownloadCommandService(
        uow_factory=lambda: SQLiteUnitOfWork(state.database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        pack_repository_factory=lambda uow: PackRepository(uow.connection),
        backend=state.backend,
        trackers=FakeTrackers(),
        rate_limiter=RateLimiter(settings=settings, clock_ms=lambda: 100),
        machine_space=state.store,
        settings=settings,
        clock_ms=lambda: 100,
        planned_gid=lambda attempt_id: derive_planned_gid(attempt_id, pepper="follow-test"),
        attempt_broadcast=state.lifecycle,
        preflight=HttpPreflight(client=FakePreflightClient()),
    )
    recording_commands = RecordingFollowCommands(commands)
    follow = RecordingFollow(
        TorrentFollowService(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            repository_factory=lambda uow: DownloadRepository(uow.connection),
            commands=recording_commands,
            content_store=state.store,
            backend=state.backend,
            clock_ms=lambda: 100,
        ),
        recording_commands,
    )
    state.lifecycle.follow = follow
    return follow


async def set_preferences(state: Runtime, user_id: int, preferences: DownloadPreferences) -> None:
    async with SQLiteUnitOfWork(state.database) as uow:
        await DownloadRepository(uow.connection).set_preferences(
            user_id, preferences, 100
        )


async def read_follow(state: Runtime, user_id: int | None = None):
    async with SQLiteUnitOfWork(state.database) as uow:
        return await DownloadRepository(uow.connection).get_follow(
            source_attempt_id=state.attempt_id,
            user_id=state.user_id if user_id is None else user_id,
        )


async def complete_torrent_http(state: Runtime, payload: str) -> None:
    content = base64.b64decode(payload)
    put_download(state, content)
    await state.lifecycle.reconcile(
        observation(
            status="complete",
            completed=len(content),
            files=manifest_files(("file.bin", len(content))),
        )
    )


async def add_subscriber(state: Runtime, *, username: str = "other") -> int:
    async with SQLiteUnitOfWork(state.database) as uow:
        user_id = await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash="cd" * 32,
            is_admin=False,
            is_initial_password=False,
            quota_bytes=10_000,
            now_ms=1,
        )
        await DownloadRepository(uow.connection).create_subscription(
            attempt_id=state.attempt_id,
            user_id=user_id,
            reserved_bytes=0,
            display_name="other-file.bin",
            display_uri=None,
            now_ms=1,
        )
        return user_id


async def prepare_http_attempt(
    state: Runtime, payload: str, display_name: str
):
    content = base64.b64decode(payload)
    manifest = (ManifestEntry("file.bin", len(content)),)
    async with SQLiteUnitOfWork(state.database) as uow:
        downloads = DownloadRepository(uow.connection)
        resource_key = "http:follow:" + display_name
        source_id = await downloads.create_source(
            kind="http",
            resource_key=resource_key,
            payload_json="{}",
            options_json="{}",
            selected_file_indexes_json=None,
            display_name=display_name,
            display_uri="https://example.com/" + display_name,
            now_ms=1,
        )
        attempt_id = await downloads.create_attempt(
            source_id=source_id,
            resource_key=resource_key,
            gid="follow-" + display_name,
            total_length=len(content),
            now_ms=1,
        )
        await downloads.create_subscription(
            attempt_id=attempt_id,
            user_id=state.user_id,
            reserved_bytes=0,
            display_name=display_name,
            display_uri="https://example.com/" + display_name,
            now_ms=1,
        )
    directory = state.root / str(attempt_id)
    directory.mkdir()
    (directory / "file.bin").write_bytes(content)
    async with SQLiteUnitOfWork(state.database) as uow:
        attempt = await DownloadRepository(uow.connection).get_attempt(attempt_id)
    preparation = await state.lifecycle._prepare_content(attempt, manifest)
    await state.store.install(attempt_id, preparation, manifest)
    async with SQLiteUnitOfWork(state.database) as uow:
        downloads = DownloadRepository(uow.connection)
        current = await downloads.get_attempt(attempt_id)
        source = await downloads.get_source_for_attempt(attempt_id)
    return current, source, preparation, manifest


@asynccontextmanager
async def runtime(
    tmp_path: Path,
    *,
    kind: str = "http",
    total: int | None = 3,
    quota: int = 100,
    pause_code: str | None = ADMISSION_PAUSED,
    display_name: str = "file.bin",
    display_uri: str | None = None,
) -> AsyncIterator[Runtime]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    database = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(database)
    root = tmp_path / "downloads"
    root.mkdir()
    backend = LifecycleBackend()
    observations = InMemoryDownloadObservations()
    store = DownloadContentStore(root)
    connectivity = BackendConnectivity()
    async with SQLiteUnitOfWork(database) as uow:
        user_id = await AccountRepository(uow.connection).create_user(
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=quota,
            now_ms=1,
        )
        downloads = DownloadRepository(uow.connection)
        payload = (
            {"uri": "magnet:?xt=urn:btih:" + "ab" * 20}
            if kind == "magnet"
            else (
                {"torrent": make_torrent([("bundle/file.bin", 3)], name="bundle")}
                if kind == "torrent"
                else {"uris": ["https://example.com/file.bin"]}
            )
        )
        import json

        source_id = await downloads.create_source(
            kind=kind,
            resource_key=f"{kind}:key",
            payload_json=json.dumps(payload),
            options_json="{}",
            selected_file_indexes_json=None,
            display_name=display_name,
            display_uri=display_uri,
            now_ms=1,
        )
        reserved = total or 0
        attempt_id = await downloads.create_attempt(
            source_id=source_id,
            resource_key=f"{kind}:key",
            gid=GID,
            total_length=total,
            physical_reserved_bytes=reserved,
            error_code=pause_code,
            now_ms=1,
        )
        await downloads.mark_submitted(attempt_id)
        task_id = await downloads.create_subscription(
            attempt_id=attempt_id,
            user_id=user_id,
            reserved_bytes=reserved,
            display_name=display_name,
            display_uri=display_uri,
            now_ms=1,
        )
        if reserved:
            await QuotaRepository(uow.connection).reserve(user_id, reserved)
    state = Runtime(
        database, None, backend, observations, store, connectivity, user_id, attempt_id, task_id, root
    )
    state.lifecycle = make_lifecycle(state)
    try:
        yield state
    finally:
        await state.database.close()


async def read(runtime: Runtime) -> tuple[object, object, object]:
    async with SQLiteUnitOfWork(runtime.database) as uow:
        downloads = DownloadRepository(uow.connection)
        return (
            await downloads.get_attempt(runtime.attempt_id),
            await downloads.get_task(user_id=runtime.user_id, task_id=runtime.task_id),
            await QuotaRepository(uow.connection).get(runtime.user_id),
        )


async def read_manifest(runtime: Runtime) -> tuple[ManifestEntry, ...] | None:
    async with SQLiteUnitOfWork(runtime.database) as uow:
        return await DownloadRepository(uow.connection).get_manifest(runtime.attempt_id)


class DatabaseProjection:
    """广播入口用的真实投影：错误码与中文文案必须来自落库记录，而不是测试编的对象。"""

    def __init__(self, state: Runtime) -> None:
        self.state = state

    async def get_task(self, *, user_id: int, task_id: int) -> TaskProjection:
        async with SQLiteUnitOfWork(self.state.database) as uow:
            record = await DownloadRepository(uow.connection).get_task(
                user_id=user_id, task_id=task_id
            )
        return TaskProjector(
            observations=self.state.observations, clock_ms=lambda: 100
        ).project(record)


def put_download(runtime: Runtime, content: bytes = b"abc") -> Path:
    directory = runtime.root / str(runtime.attempt_id)
    directory.mkdir()
    (directory / "file.bin").write_bytes(content)
    return directory


class RecordingStore:
    """记录入库入口收到的清单：用于断言“清单外的东西根本没被看”。"""

    def __init__(self, inner: DownloadContentStore) -> None:
        self._inner = inner
        self.collect_calls: list[tuple[int, tuple[ManifestEntry, ...]]] = []
        self.install_calls: list[tuple[int, tuple[ManifestEntry, ...]]] = []

    def machine_free_bytes(self) -> int:
        return self._inner.machine_free_bytes()

    async def collect(self, attempt_id: int, manifest: tuple[ManifestEntry, ...]):
        self.collect_calls.append((attempt_id, manifest))
        return await self._inner.collect(attempt_id, manifest)

    async def install(
        self, attempt_id: int, expected, manifest: tuple[ManifestEntry, ...]
    ) -> None:
        self.install_calls.append((attempt_id, manifest))
        await self._inner.install(attempt_id, expected, manifest)

    async def cleanup_attempt(self, attempt_id: int) -> None:
        await self._inner.cleanup_attempt(attempt_id)


async def test_system_pause_resume_uses_shared_projection_and_monotonic_progress(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        paused = observation(status="paused")
        state.backend.snapshots[GID] = paused
        await state.lifecycle.reconcile(paused)

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.error_code is None
        assert task.subscription_status is SubscriptionStatus.ACTIVE
        assert quota.reserved_bytes == 3
        assert state.backend.unpause_calls == [GID]
        projected = TaskProjector(
            observations=state.observations, clock_ms=lambda: 100
        ).project(task)
        assert projected.download_speed == 9

        await state.lifecycle.reconcile(observation(completed=2))
        await state.lifecycle.reconcile(observation(completed=1))
        attempt, task, _ = await read(state)
        assert attempt.completed_length == 2
        assert task.completed_bytes == 2


async def test_external_pause_is_never_auto_resumed_and_external_resume_is_visible(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path, pause_code=None) as state:
        await state.lifecycle.reconcile(observation(status="paused"))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.PAUSED
        assert attempt.error_code == EXTERNAL_PAUSED
        assert state.backend.unpause_calls == []

        await state.lifecycle.reconcile(observation(status="active"))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.error_code is None


async def test_rpc_unavailable_discards_old_snapshot_without_writing_old_state(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        state.observations.put(observation(status="active", completed=2))
        state.backend.unpause_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await state.lifecycle.reconcile(observation(status="paused"))

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.completed_length == 0
        assert attempt.error_code == ADMISSION_PAUSED
        assert state.observations.get(GID) is None


async def test_completion_installs_content_and_atomically_completes_quota_and_subscription(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        source = put_download(state)
        complete = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        await asyncio.gather(state.lifecycle.reconcile(complete), state.lifecycle.reconcile(complete))

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.completed_content_id is not None
        assert attempt.result_consumed_at_ms == 100
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0
        assert not source.exists()
        assert state.backend.remove_calls == [GID]
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
            assert (state.root / content.storage_path).read_bytes() == b"abc"
            assert await ContentRepository(uow.connection).find_user_file(
                user_id=state.user_id, content_id=content.id
            ) is not None
        # 终态后观测与 attempt 锁都不得常驻；并发 reconcile 的引用计数必须归零。
        assert state.observations.get(GID) is None
        assert state.lifecycle._locks == {}
        assert state.lifecycle._lock_refs == {}


async def test_attempt_lock_outlives_waiters_and_is_removed_after_the_last_user(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            async with state.lifecycle._attempt_lock(state.attempt_id):
                entered.set()
                await release.wait()

        first = asyncio.create_task(hold())
        await entered.wait()
        second = asyncio.create_task(state.lifecycle.broadcast_attempt(state.attempt_id))
        await asyncio.sleep(0.01)
        # 第二个使用者已登记等待：第一个退出后条目必须还在，否则互斥失效。
        assert state.attempt_id in state.lifecycle._locks
        release.set()
        await asyncio.gather(first, second)
        assert state.lifecycle._locks == {}
        assert state.lifecycle._lock_refs == {}


async def test_completion_persists_manifest_in_the_same_transaction_as_the_intent(
    tmp_path: Path,
) -> None:
    """HTTP 单文件：观测到完成那一刻，清单与完成意图一起落库。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=3,
                files=(ObservedFile("file.bin", 3, 3, True, "file.bin", 1),),
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.ingestion_started_at_ms is not None
        assert attempt.completed_content_id is not None
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert await read_manifest(state) == (ManifestEntry("file.bin", 3),)


async def test_bt_multi_file_completion_persists_relative_paths_for_subdirectories(
    tmp_path: Path,
) -> None:
    """BT 多文件：清单存 attempt 内相对路径——basename 无法定位 `{种子名}/子目录/文件`。"""
    async with runtime(tmp_path, kind="torrent", total=5) as state:
        directory = state.root / str(state.attempt_id)
        (directory / "bundle" / "sub").mkdir(parents=True)
        (directory / "bundle" / "sub" / "a.bin").write_bytes(b"abc")
        (directory / "bundle" / "b.bin").write_bytes(b"de")
        await state.lifecycle.reconcile(
            observation(
                status="complete",
                total=5,
                completed=5,
                files=(
                    ObservedFile("a.bin", 3, 3, True, "bundle/sub/a.bin", 1),
                    ObservedFile("b.bin", 2, 2, True, "bundle/b.bin", 2),
                ),
            )
        )

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 5
        assert await read_manifest(state) == (
            ManifestEntry("bundle/sub/a.bin", 3),
            ManifestEntry("bundle/b.bin", 2),
        )


async def test_manifest_keeps_only_selected_files(tmp_path: Path) -> None:
    """子集下载：未选中项 aria2 不落盘（bt-remove-unselected-file），清单只记应存在的文件。"""
    async with runtime(tmp_path, kind="torrent", total=3) as state:
        directory = state.root / str(state.attempt_id)
        (directory / "bundle").mkdir(parents=True)
        (directory / "bundle" / "picked.bin").write_bytes(b"abc")
        await state.lifecycle.reconcile(
            observation(
                status="complete",
                total=3,
                completed=3,
                files=(
                    ObservedFile("picked.bin", 3, 3, True, "bundle/picked.bin", 1),
                    ObservedFile("skipped.bin", 1, 0, False, "bundle/skipped.bin", 2),
                ),
            )
        )

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert await read_manifest(state) == (ManifestEntry("bundle/picked.bin", 3),)


@pytest.mark.parametrize(
    "files",
    [
        (),
        (ObservedFile("file.bin", 3, 3, False, "file.bin", 1),),
    ],
    ids=["no-files", "all-unselected"],
)
async def test_completion_without_usable_manifest_settles_as_manifest_unavailable(
    tmp_path: Path, files: tuple[ObservedFile, ...]
) -> None:
    """凑不出清单的完成观测不再无限重试：重观测也拿不到可信文件就判死并保留文件。

    完成态的 aria2 报告必然有文件列表，空观测/全未选中只能说明“不知道”，所以不落
    空清单；重观测仍是同样结果时不猜内容，按 manifest_unavailable 收尾。
    """
    async with runtime(tmp_path) as state:
        directory = put_download(state)
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=files
        )

        await state.lifecycle.reconcile(
            observation(status="complete", completed=3, files=files)
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "manifest_unavailable"
        assert attempt.completed_content_id is None
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.reserved_bytes == 0
        assert await read_manifest(state) is None
        async with SQLiteUnitOfWork(state.database) as uow:
            assert (await uow.connection.execute(select(content_objects))).all() == []
        assert (directory / "file.bin").read_bytes() == b"abc", "无法核对的文件留在盘上"
        assert state.observations.get(GID) is None


async def test_missing_manifest_is_restored_from_a_fresh_snapshot(tmp_path: Path) -> None:
    """无清单（升级前的未完成入库）但 aria2 仍可观测：补写清单后同轮入库，不进终态。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )

        assert await state.lifecycle.recover_ingestions() is True

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0
        assert await read_manifest(state) == (ManifestEntry("file.bin", 3),)


async def test_ingestion_retries_after_install_hits_deleting_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )

        real_install = state.store.install
        install_calls = 0

        async def flaky_install(
            attempt_id: int,
            expected: ContentPreparation,
            manifest: tuple[ManifestEntry, ...],
        ) -> None:
            nonlocal install_calls
            install_calls += 1
            if install_calls == 1:
                raise DomainError(ErrorCode.INVALID_STATE, "目标正在删除，稍后重试")
            await real_install(attempt_id, expected, manifest)

        monkeypatch.setattr(state.store, "install", flaky_install)

        assert await state.lifecycle.recover_ingestions() is False
        attempt, task, _ = await read(state)
        assert attempt.status is not AttemptStatus.COMPLETED, "首次命中删除标记不得完成入库"
        assert attempt.status is not AttemptStatus.FAILED, "未到入库超时不得判死"
        assert task.subscription_status is not SubscriptionStatus.COMPLETED
        claimed_content_id = attempt.completed_content_id
        assert claimed_content_id is not None

        assert await state.lifecycle.recover_ingestions() is True
        attempt, task, _ = await read(state)
        assert install_calls == 2
        assert attempt.completed_content_id == claimed_content_id
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        canonical = state.root / f"objects/file-{hashlib.sha256(b'abc').hexdigest()}"
        assert canonical.read_bytes() == b"abc"


async def test_manifest_unavailable_keeps_files_releases_quota_and_broadcasts(
    tmp_path: Path,
) -> None:
    """aria2 丢失该任务且过了宽限：失败终态 + 文件保留 + 配额释放 + 终态帧。"""
    async with runtime(tmp_path) as state:
        directory = put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        bus = TaskBroadcast()
        sink = bus.subscribe(state.user_id)
        state.lifecycle.broadcast = bus
        state.lifecycle.queries = DatabaseProjection(state)

        assert await state.lifecycle.recover_ingestions() is True
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED, "宽限内不判死"
        assert quota.reserved_bytes == 3
        sink.queue.clear()  # 宽限期内的非终态帧不参与下面的终态断言

        now[0] += 10_000
        assert await state.lifecycle.recover_ingestions() is True

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "manifest_unavailable"
        assert attempt.result_consumed_at_ms is not None
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.reserved_bytes == 0
        assert [message.payload["error_message"] for message in sink.queue] == [
            "下载完成后无法核对文件清单，文件已保留在下载目录中，请联系管理员处理"
        ]

        # 终态清理循环不得删掉保留的文件：清理入口只看“已收尾”标记，这里已经记下。
        assert await state.lifecycle.cleanup_terminal() is True
        assert (directory / "file.bin").read_bytes() == b"abc"


async def test_manifest_restore_waits_out_the_missing_grace_and_then_recovers(
    tmp_path: Path,
) -> None:
    """aria2 重启 reload 的瞬间查不到任务：宽限内只重试，恢复可观测后照常补清单入库。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]

        assert await state.lifecycle.recover_ingestions() is True
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED, "首次查不到任务不算判死"
        assert quota.reserved_bytes == 3

        now[0] += 5_000
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        assert await state.lifecycle.recover_ingestions() is True

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0
        assert await read_manifest(state) == (ManifestEntry("file.bin", 3),)


async def test_manifest_restore_transport_failure_waits_for_the_ingestion_timeout(
    tmp_path: Path,
) -> None:
    """连不上 aria2 不等于任务丢失：先保持可重试，超时判死的错误码是 manifest_unavailable。"""
    async with runtime(tmp_path) as state:
        directory = put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        state.lifecycle.ingestion_timeout_ms = 10_000
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")

        assert await state.lifecycle.recover_ingestions() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED, "暂时连不上 aria2 不判死"
        assert attempt.ingestion_started_at_ms == 100
        assert quota.reserved_bytes == 3

        now[0] += 9_999
        assert await state.lifecycle.recover_ingestions() is False
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED

        now[0] += 1
        assert await state.lifecycle.recover_ingestions() is False
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "manifest_unavailable"
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.reserved_bytes == 0
        assert (directory / "file.bin").read_bytes() == b"abc"


async def test_manifest_size_mismatch_is_retryable_and_never_judged_dead(
    tmp_path: Path,
) -> None:
    """aria2 报告 5 字节而磁盘只有 3 字节（还在写/异常）：按可重试处理，补齐后照常入库。"""
    async with runtime(tmp_path, total=5) as state:
        directory = put_download(state, b"abc")

        with pytest.raises(DomainError) as caught:
            await state.lifecycle.reconcile(
                observation(
                    status="complete",
                    total=5,
                    completed=5,
                    files=manifest_files(("file.bin", 5)),
                )
            )

        assert caught.value.code is ErrorCode.INVALID_STATE
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.ingestion_started_at_ms == 100, "完成意图保留，等下一轮重试"
        assert attempt.completed_content_id is None
        assert task.subscription_status is SubscriptionStatus.QUEUED
        assert quota.used_bytes == 0
        async with SQLiteUnitOfWork(state.database) as uow:
            assert (await uow.connection.execute(select(content_objects))).all() == []

        (directory / "file.bin").write_bytes(b"abcde")  # 磁盘补齐到清单大小
        assert await state.lifecycle.recover_ingestions() is True
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 5


async def test_manifest_write_failure_rolls_back_the_completion_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_manifest(
        self: DownloadRepository,
        attempt_id: int,
        *,
        entries: tuple[ManifestEntry, ...],
        now_ms: int,
    ) -> None:
        raise RuntimeError("清单写入失败")

    async with runtime(tmp_path) as state:
        source = put_download(state)
        monkeypatch.setattr(DownloadRepository, "record_manifest", failing_manifest)
        with pytest.raises(RuntimeError):
            await state.lifecycle.reconcile(
                observation(
                    status="complete",
                    completed=3,
                    files=(ObservedFile("file.bin", 3, 3, True, "file.bin", 1),),
                )
            )

        attempt, task, _ = await read(state)
        # 清单写入失败 → 同一事务里先写的完成意图一起回滚，不可能出现“意图在、清单丢”。
        assert attempt.ingestion_started_at_ms is None
        assert attempt.completed_content_id is None
        assert attempt.status is AttemptStatus.QUEUED
        assert task.subscription_status is SubscriptionStatus.QUEUED
        assert await read_manifest(state) is None
        assert source.is_dir()  # 半成品未被当成成功结果删掉


async def test_restart_recovery_ingestion_keeps_the_manifest_written_at_completion(
    tmp_path: Path,
) -> None:
    """恢复路径的完成意图写入（_ingest(attempt, None)）不改写也不丢失已有清单。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            await repository.start_ingestion(state.attempt_id, expected_gid=GID, now_ms=2)
            await repository.record_manifest(
                state.attempt_id, entries=(ManifestEntry("file.bin", 3),), now_ms=2
            )

        await state.database.close()
        state.database = SQLiteDatabase(tmp_path / "v2.db")
        restarted = make_lifecycle(state)
        assert await restarted.recover_ingestions() is True

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 3
        assert await read_manifest(state) == (ManifestEntry("file.bin", 3),)


async def test_torrent_subset_completion_ignores_control_file_residue(tmp_path: Path) -> None:
    """回归（缺陷2）：选择子集 torrent 完成后 aria2 按 <种子名>.aria2 留下控制文件；
    清单只含选中的文件，残留既不参与入库也没被删（不再是“清扫后重扫描”）。"""
    async with runtime(tmp_path, kind="torrent", total=3) as state:
        store = RecordingStore(state.store)
        state.lifecycle.content_store = store  # type: ignore[assignment]
        directory = state.root / str(state.attempt_id)
        (directory / "bundle").mkdir(parents=True)
        (directory / "bundle" / "file.bin").write_bytes(b"abc")
        (directory / "bundle.aria2").write_bytes(b"aria2 control")
        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=3,
                files=manifest_files(("bundle/file.bin", 3)),
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert store.collect_calls == [
            (state.attempt_id, (ManifestEntry("bundle/file.bin", 3),))
        ]
        assert store.install_calls == [
            (state.attempt_id, (ManifestEntry("bundle/file.bin", 3),))
        ]
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        async with SQLiteUnitOfWork(state.database) as uow:
            rows = (
                await uow.connection.execute(
                    select(content_entries.c.path)
                    .where(content_entries.c.content_id == attempt.completed_content_id)
                    .order_by(content_entries.c.path)
                )
            ).scalars().all()
        assert rows == ["bundle", "bundle/file.bin"], "控制文件不进内容"


async def test_magnet_completion_ingests_the_reported_name_and_ignores_residue(
    tmp_path: Path,
) -> None:
    """生产回归（ingestion_timeout）：无 dn 磁力的 display_name 是 info 哈希，
    aria2 却用种子真名落盘；入库只听清单，清单外残留（含 .aria2）不参与也不被删。"""
    async with runtime(
        tmp_path, kind="magnet", total=3, display_name="ab" * 20, pause_code=None
    ) as state:
        store = RecordingStore(state.store)
        state.lifecycle.content_store = store  # type: ignore[assignment]
        directory = state.root / str(state.attempt_id)
        directory.mkdir()
        (directory / "Real Torrent Name.bin").write_bytes(b"abc")
        (directory / "Real Torrent Name.aria2").write_bytes(b"aria2 control")

        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=3,
                files=manifest_files(("Real Torrent Name.bin", 3)),
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.completed_content_id is not None
        assert store.collect_calls == [
            (state.attempt_id, (ManifestEntry("Real Torrent Name.bin", 3),))
        ]
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
        assert content.kind is ContentKind.FILE
        assert content.digest == hashlib.sha256(b"abc").hexdigest()
        assert (state.root / content.storage_path).read_bytes() == b"abc"
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3


async def test_bt_completion_ingests_only_the_reported_multi_file_manifest(
    tmp_path: Path,
) -> None:
    """BT 多文件：清单带子目录路径，主目录与子文件旁的控制文件残留都不进内容。"""
    async with runtime(tmp_path, kind="torrent", total=6) as state:
        store = RecordingStore(state.store)
        state.lifecycle.content_store = store  # type: ignore[assignment]
        directory = state.root / str(state.attempt_id)
        (directory / "bundle").mkdir(parents=True)
        (directory / "bundle" / "file.bin").write_bytes(b"abc")
        (directory / "bundle" / "extra.bin").write_bytes(b"def")
        (directory / "bundle.aria2").write_bytes(b"aria2 control")
        (directory / "bundle" / "file.bin.aria2").write_bytes(b"aria2 control")

        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=6,
                files=manifest_files(("bundle/file.bin", 3), ("bundle/extra.bin", 3)),
            )
        )

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert store.collect_calls == [
            (
                state.attempt_id,
                (ManifestEntry("bundle/file.bin", 3), ManifestEntry("bundle/extra.bin", 3)),
            )
        ]
        assert quota.used_bytes == 6
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
            rows = (
                await uow.connection.execute(
                    select(content_entries.c.path)
                    .where(content_entries.c.content_id == content.id)
                    .order_by(content_entries.c.path)
                )
            ).scalars().all()
        assert rows == ["bundle", "bundle/extra.bin", "bundle/file.bin"]
        assert not (state.root / content.storage_path / "bundle.aria2").exists()


async def test_http_user_content_named_aria2_suffix_is_content_when_reported(
    tmp_path: Path,
) -> None:
    """回归（评审阻断项）：`.aria2` 后缀不再是判据。

    清单报了它 → 就是用户内容，照常入库，绝不删；清单没报它 → 不参与入库。
    """
    async with runtime(tmp_path) as state:
        directory = state.root / str(state.attempt_id)
        directory.mkdir()
        (directory / "user-data.aria2").write_bytes(b"user content")

        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=12,
                files=manifest_files(("user-data.aria2", 12)),
            )
        )

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 12
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
        assert content.digest == hashlib.sha256(b"user content").hexdigest()
        assert (state.root / content.storage_path).read_bytes() == b"user content"


async def test_ingestion_never_parses_the_source_payload(tmp_path: Path) -> None:
    """入库只看清单，不解析种子载荷：载荷坏掉也不会变成新的致命错误来源。"""
    async with runtime(tmp_path, kind="torrent", total=3) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            await uow.connection.execute(
                text("UPDATE download_sources SET payload_json = :payload WHERE id = 1"),
                {"payload": '{"torrent": 123}'},
            )
        directory = state.root / str(state.attempt_id)
        directory.mkdir()
        (directory / "file.bin").write_bytes(b"abc")
        (directory / "file.bin.aria2").write_bytes(b"aria2 control")

        await state.lifecycle.reconcile(
            observation(
                status="complete",
                completed=3,
                files=manifest_files(("file.bin", 3)),
            )
        )

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED


async def test_completion_failure_rolls_back_references_and_releases_reservation(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            content = ContentRepository(uow.connection)
            existing_id = await content.create_object(
                kind="file", digest="cd" * 32, size=1, storage_path="objects/existing", now_ms=1
            )
            await content.add_user_file(
                user_id=state.user_id,
                content_id=existing_id,
                display_name="file.bin",
                now_ms=1,
            )
            await QuotaRepository(uow.connection).complete_download(
                state.user_id, 0, content_size=1, already_owned=False
            )
        put_download(state)
        await state.lifecycle.reconcile(
            observation(
                status="complete", completed=3, files=manifest_files(("file.bin", 3))
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.used_bytes == 1
        assert quota.reserved_bytes == 0
        async with SQLiteUnitOfWork(state.database) as uow:
            assert (
                await uow.connection.execute(
                    select(user_files).where(user_files.c.user_id == state.user_id)
                )
            ).all()[0].content_id == existing_id


async def test_completion_wins_a_concurrent_failure_without_double_accounting(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        started = asyncio.Event()
        release = asyncio.Event()
        original_collect = state.store.collect

        async def slow_collect(attempt_id: int, manifest):
            started.set()
            await release.wait()
            return await original_collect(attempt_id, manifest)

        state.store.collect = slow_collect  # type: ignore[method-assign]
        completing = asyncio.create_task(
            state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        )
        await started.wait()
        failing = asyncio.create_task(state.lifecycle.reconcile(observation(status="error")))
        release.set()
        await asyncio.gather(completing, failing)

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0


async def test_error_observation_records_native_aria2_error_code(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """aria2 给出原生 errorCode 时必须落库并写日志，否则失败只剩一句通用文案。"""
    async with runtime(tmp_path) as state:
        with caplog.at_level(logging.WARNING):
            await state.lifecycle.reconcile(
                observation(status="error", error_code="7", error_message="Stop downloading torrent")
            )

        attempt, task, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "aria2_native_7"
        assert task.error_code == "aria2_native_7"
        assert f"gid={GID}" in caplog.text
        assert "error_code=7" in caplog.text
        assert "Stop downloading torrent" in caplog.text


async def test_native_failure_rpc_payload_hides_raw_backend_message(tmp_path: Path) -> None:
    """tellStatus/tellStopped 共用的投影：原生码还原成数字，原始 errorMessage 不得出现。"""
    raw_message = "Stop downloading torrent. URI=https://tracker.internal/announce"
    async with runtime(tmp_path) as state:
        await state.lifecycle.reconcile(
            observation(status="error", error_code="7", error_message=raw_message)
        )

        projection = await DatabaseProjection(state).get_task(
            user_id=state.user_id, task_id=state.task_id
        )
        payload = tell_status_payload(projection, "virtual-gid")
        assert payload["errorCode"] == "7"
        assert payload["errorMessage"] == "服务器后端失败"
        blob = str(payload)
        assert "aria2" not in blob, "后端产品名不得出现在 RPC 响应里"
        assert raw_message not in blob
        assert "tracker.internal" not in blob

        stopped = slice_window([projection], 0, 10)
        assert [tell_status_payload(item, "virtual-gid")["errorCode"] for item in stopped] == ["7"]
        assert raw_message not in str(stopped)


async def test_error_observation_without_native_code_keeps_legacy_error_code(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        await state.lifecycle.reconcile(observation(status="error"))

        attempt, task, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "aria2_error"
        assert task.error_code == "aria2_error"


async def test_removed_observation_keeps_removed_error_code(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        await state.lifecycle.reconcile(observation(status="removed", error_code="31"))

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "aria2_removed"


async def test_magnet_handoff_fences_old_gid_and_recovers_payload_queue(tmp_path: Path) -> None:
    async with runtime(tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED) as state:
        state.backend.snapshots[PAYLOAD_GID] = observation(PAYLOAD_GID, "paused")
        parent = observation(status="complete", total=0, followed_by=(PAYLOAD_GID,))
        await state.lifecycle.reconcile(parent)

        attempt, task, _ = await read(state)
        assert attempt.gid == PAYLOAD_GID
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.error_code is None
        assert task.subscription_status is SubscriptionStatus.ACTIVE
        assert state.backend.remove_calls == [GID]
        assert state.backend.unpause_calls == [PAYLOAD_GID]

        await state.lifecycle.reconcile(observation(status="error", completed=3))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE


async def test_handoff_transport_failure_keeps_recoverable_payload_intent(tmp_path: Path) -> None:
    async with runtime(tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED) as state:
        state.backend.snapshot_errors[PAYLOAD_GID] = DomainError(
            ErrorCode.RPC_UNAVAILABLE, "offline"
        )
        state.observations.put(observation(status="active", total=None))
        await state.lifecycle.reconcile(
            observation(status="complete", total=0, followed_by=(PAYLOAD_GID,))
        )

        attempt, _, _ = await read(state)
        assert attempt.gid == PAYLOAD_GID
        assert attempt.status is AttemptStatus.WAITING
        assert attempt.error_code == ADMISSION_PAUSED
        assert state.observations.get(GID) is None
        assert state.observations.get(PAYLOAD_GID) is None


@pytest.mark.parametrize("targets", [(PAYLOAD_GID, "another"), (GID,)])
async def test_invalid_handoff_stops_all_candidates_then_fails(
    tmp_path: Path, targets: tuple[str, ...]
) -> None:
    async with runtime(
        tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED
    ) as state:
        await state.lifecycle.reconcile(
            observation(status="complete", total=0, followed_by=targets)
        )
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "handoff_invalid"
        assert task.error_code == "handoff_invalid"
        assert state.backend.stop_calls == list(targets)

        await state.lifecycle.reconcile(
            observation(status="complete", total=0, followed_by=targets)
        )
        assert state.backend.stop_calls == list(targets)


async def test_duplicate_single_handoff_target_is_normalized_and_accepted(
    tmp_path: Path,
) -> None:
    async with runtime(
        tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED
    ) as state:
        state.backend.snapshots[PAYLOAD_GID] = observation(PAYLOAD_GID, "paused")
        await state.lifecycle.reconcile(
            observation(
                status="complete", total=0,
                followed_by=(PAYLOAD_GID, PAYLOAD_GID),
            )
        )
        attempt, _task, _quota = await read(state)
        assert attempt.gid == PAYLOAD_GID
        assert state.backend.stop_calls == []
        assert state.backend.remove_calls == [GID]


async def test_invalid_handoff_stop_failure_retries_next_round(tmp_path: Path) -> None:
    async with runtime(
        tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED
    ) as state:
        state.backend.stop_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await state.lifecycle.reconcile(
            observation(
                status="complete", total=0,
                followed_by=(PAYLOAD_GID, "another"),
            )
        )
        attempt, _task, _quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.error_code == METADATA_ADMISSION_PAUSED
        assert state.backend.stop_calls == [PAYLOAD_GID]

        state.backend.stop_error = None
        await state.lifecycle.reconcile(
            observation(
                status="complete", total=0,
                followed_by=(PAYLOAD_GID, "another"),
            )
        )
        attempt, _task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "handoff_invalid"
        assert state.backend.stop_calls == [PAYLOAD_GID, PAYLOAD_GID, "another"]


async def test_metadata_without_followed_by_does_not_ingest(tmp_path: Path) -> None:
    async with runtime(
        tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED
    ) as state:
        await state.lifecycle.reconcile(observation(status="complete", total=0))
        attempt, _task, _quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.completed_content_id is None


async def test_magnet_metadata_complete_without_pause_code_ingests(tmp_path: Path) -> None:
    """新磁力以 bt-metadata-only 只下元数据：提交不带暂停码；aria2 的 complete 快照把元数据报成

    "[METADATA]<infoHash>"（length 是 bencoded info 字节数），_parse_snapshot 要映射到另存的
    {dir}/<infoHash>.torrent 并取实际大小，_ingest 才能按清单收到文件并对磁力调 plan()。
    """
    async with runtime(tmp_path, kind="magnet", total=None, pause_code=None) as state:
        follow = enable_follow(state)
        payload = make_torrent([("file.bin", 3)], name="bundle")
        content = base64.b64decode(payload)
        info_hash = parse_torrent(payload).info_hash
        directory = state.root / str(state.attempt_id)
        directory.mkdir()
        (directory / f"{info_hash}.torrent").write_bytes(content)
        client = Aria2SubmissionClient(settings=SystemSettings, download_directory=state.root)

        snapshot = client._parse_snapshot(
            {
                "gid": GID,
                "status": "complete",
                "infoHash": info_hash,
                "totalLength": "134",
                "completedLength": "134",
                "files": [
                    {
                        "path": f"[METADATA]{info_hash}",
                        "length": "134",
                        "completedLength": "134",
                        "index": "1",
                        "selected": "true",
                    }
                ],
            },
            GID,
            state.attempt_id,
        )

        await state.lifecycle.reconcile(snapshot)

        attempt, task, _ = await read(state)
        assert attempt.error_code is None
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.completed_content_id is not None
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert state.backend.unpause_calls == []
        assert follow.kwargs != {}, "入库后必须对磁力源任务调用 plan()"


async def test_legacy_magnet_with_metadata_pause_still_skips_ingest(tmp_path: Path) -> None:
    """升级前的老磁力：error_code 仍是 METADATA_ADMISSION_PAUSED，种子文件已在位也只重新排队观测，不入库；

    被 pause-metadata 暂停时走 _resume 但不清码，之后 complete 仍交给 Legacy 跳过分支。
    """
    async with runtime(
        tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED
    ) as state:
        put_download(state)
        complete = observation(status="complete", completed=3, files=manifest_files(("file.bin", 3)))

        await state.lifecycle.reconcile(complete)

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.completed_content_id is None
        assert attempt.error_code == METADATA_ADMISSION_PAUSED
        assert state.backend.unpause_calls == []
        assert state.observations.get(GID) is complete

        state.backend.snapshots[GID] = observation(status="paused", total=None)
        await state.lifecycle.reconcile(observation(status="paused", total=None))
        attempt, _, _ = await read(state)
        assert state.backend.unpause_calls == [GID]
        assert attempt.error_code == METADATA_ADMISSION_PAUSED

        await state.lifecycle.reconcile(complete)
        attempt, _, _ = await read(state)
        assert attempt.completed_content_id is None
        assert attempt.error_code == METADATA_ADMISSION_PAUSED


async def test_failure_releases_once_and_admission_stop_failure_remains_recoverable(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        source = put_download(state)
        await state.lifecycle.reconcile(observation(status="error"))
        await state.lifecycle.reconcile(observation(status="error"))
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.submission_state == "submitted"
        assert quota.reserved_bytes == 0
        assert not source.exists()
        assert state.backend.remove_calls == [GID]
        assert state.observations.get(GID) is None

    async with runtime(tmp_path / "stop", total=None, quota=2) as state:
        state.backend.stop_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await state.lifecycle.reconcile(observation(status="active", total=3))
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.submission_state == "uncertain"
        assert quota.reserved_bytes == 0
        assert state.backend.remove_calls == []


async def test_poll_isolates_item_failure_and_orphan_cleanup_only_stops_unknown_gids(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            downloads = DownloadRepository(uow.connection)
            source_id = await downloads.create_source(
                kind="http", resource_key="http:second", payload_json="{}", options_json="{}",
                selected_file_indexes_json=None, display_name="second", display_uri=None, now_ms=2,
            )
            second_id = await downloads.create_attempt(
                source_id=source_id, resource_key="http:second", gid=PAYLOAD_GID,
                total_length=0, now_ms=2, error_code=ADMISSION_PAUSED,
            )
            await downloads.mark_submitted(second_id)
            await downloads.create_subscription(
                attempt_id=second_id, user_id=state.user_id, reserved_bytes=0,
                display_name="second", display_uri=None, now_ms=2,
            )
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        state.backend.snapshots[PAYLOAD_GID] = observation(PAYLOAD_GID, "active", total=0)

        assert await state.lifecycle.reconcile_live() is False
        async with SQLiteUnitOfWork(state.database) as uow:
            second = await DownloadRepository(uow.connection).get_attempt(second_id)
            assert second.status is AttemptStatus.ACTIVE

        state.backend.live_gids = [GID, "child", "orphan"]
        state.backend.live_following = {"child": (GID,)}
        await state.lifecycle.purge_orphans()
        assert state.backend.stop_calls == ["orphan"]

        state.backend.live_gids = [GID, "child"]
        state.backend.live_following = {"child": ("unknown-parent",)}
        state.backend.stop_calls.clear()
        await state.lifecycle.purge_orphans()
        assert state.backend.stop_calls == ["child"]


async def test_listener_reconnects_with_backoff_and_polling_worker_is_cancellable(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        delays: list[float] = []

        async def stop_after_two(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 2:
                raise asyncio.CancelledError

        state.lifecycle.sleep = stop_after_two
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_listener()
        assert delays == [1.5, 2.5]

        state.backend.snapshots[GID] = observation(status="active")
        polling_delays: list[float] = []

        async def stop_polling(delay: float) -> None:
            polling_delays.append(delay)
            raise asyncio.CancelledError

        state.lifecycle.sleep = stop_polling
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_polling()
        state.backend.snapshots.clear()
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_polling()
        assert polling_delays == [2.0, 2.0]


async def leave_no_tasks(state: Runtime) -> None:
    """清空任务表：构造真正空闲的轮询起点（无 live 任务、无入库意图）。"""
    async with SQLiteUnitOfWork(state.database) as uow:
        await uow.connection.execute(text("DELETE FROM task_subscriptions"))
        await uow.connection.execute(text("DELETE FROM download_attempts"))


async def poll_cycles_on_clock(
    lifecycle: DownloadLifecycleService, clock: FakeClock, cycles: int, *, step_ms: int = 2_000
) -> None:
    """驱动 cycles 轮 run_polling；每轮睡眠把假时钟推进 step_ms，模拟真实节拍。"""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        clock.advance(step_ms)
        if len(delays) == cycles:
            raise asyncio.CancelledError

    lifecycle.sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        await lifecycle.run_polling()
    assert delays == [2.0] * cycles


async def seed_attempt(state: Runtime, gid: str, *, status: AttemptStatus = AttemptStatus.ACTIVE) -> int:
    """直接造一个提交过的尝试与订阅：live 形态或未清理终态。"""
    async with SQLiteUnitOfWork(state.database) as uow:
        downloads = DownloadRepository(uow.connection)
        source_id = await downloads.create_source(
            kind="magnet",
            resource_key=f"magnet:{gid}",
            payload_json='{"uri":"magnet:?xt=urn:btih:' + "ab" * 20 + '"}',
            options_json="{}",
            selected_file_indexes_json=None,
            display_name=f"live-{gid}.bin",
            display_uri=None,
            now_ms=1,
        )
        attempt_id = await downloads.create_attempt(
            source_id=source_id,
            resource_key=f"magnet:{gid}",
            gid=gid,
            status=status,
            total_length=3,
            physical_reserved_bytes=3,
            now_ms=1,
        )
        if status in (AttemptStatus.QUEUED, AttemptStatus.ACTIVE, AttemptStatus.WAITING, AttemptStatus.PAUSED):
            await downloads.mark_submitted(attempt_id)
        await downloads.create_subscription(
            attempt_id=attempt_id,
            user_id=state.user_id,
            reserved_bytes=3,
            display_name=f"live-{gid}.bin",
            display_uri=None,
            now_ms=1,
        )
        await QuotaRepository(uow.connection).reserve(state.user_id, 3)
    return attempt_id


async def test_idle_polling_probe_flips_backend_status_both_directions(
    tmp_path: Path,
) -> None:
    """慢速模式下连通性探测每 60 秒一次；成功与失败照常翻转横幅。"""
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        clock = FakeClock(100)
        state.lifecycle = make_lifecycle(state, clock_ms=clock)
        state.connectivity.record_failure()
        state.connectivity.record_failure()
        assert state.connectivity.status(is_admin=True).status == "degraded"

        await poll_cycles_on_clock(state.lifecycle, clock, 1)  # 首轮立即探测
        assert state.backend.version_calls == 1
        assert state.connectivity.status(is_admin=True).status == "ok"

        state.backend.version_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await poll_cycles_on_clock(state.lifecycle, clock, 5)  # 10 秒内不到 60 秒：不探测
        assert state.backend.version_calls == 1
        clock.advance(60_000)
        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        assert state.backend.version_calls == 2
        assert state.connectivity.status(is_admin=True).status == "ok"
        clock.advance(60_000)
        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        assert state.backend.version_calls == 3
        assert state.connectivity.status(is_admin=True).status == "degraded"

        state.backend.version_error = None
        clock.advance(60_000)
        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        assert state.connectivity.status(is_admin=True).status == "ok"


async def test_polling_probe_timeout_does_not_stall_the_loop(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        clock = FakeClock(100)
        state.lifecycle = make_lifecycle(state, clock_ms=clock)
        state.lifecycle.probe_timeout_seconds = 0.01
        state.backend.version_hangs = True
        started = time.monotonic()
        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        clock.advance(60_000)
        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        assert time.monotonic() - started < 2
        assert state.backend.version_calls == 2
        assert state.connectivity.status(is_admin=True).status == "degraded"


async def test_idle_polling_probes_backend_once_per_minute(tmp_path: Path) -> None:
    """AC4：慢速模式下 60 秒内对 aria2 恰好一次连通性探测。"""
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        clock = FakeClock(100)
        state.lifecycle = make_lifecycle(state, clock_ms=clock)
        await poll_cycles_on_clock(state.lifecycle, clock, 30)  # t = 0.1 s … 58.1 s
        assert state.backend.version_calls == 1
        await poll_cycles_on_clock(state.lifecycle, clock, 1)  # t = 60.1 s
        assert state.backend.version_calls == 2


@pytest.mark.parametrize(
    ("condition", "expected"),
    [("none", False), ("live", True), ("ingesting", True), ("uncleaned", True)],
)
async def test_slow_mode_judgement_tracks_live_ingesting_and_uncleaned_work(
    tmp_path: Path, condition: str, expected: bool
) -> None:
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        if condition == "live":
            await seed_attempt(state, "00000000000000c1")
        elif condition == "ingesting":
            attempt_id = await seed_attempt(state, "00000000000000c2")
            async with SQLiteUnitOfWork(state.database) as uow:
                content_id = await ContentRepository(uow.connection).create_object(
                    kind="file", digest="ab" * 32, size=3, storage_path="objects/file-ingest", now_ms=2
                )
                await DownloadRepository(uow.connection).begin_completion(
                    attempt_id, expected_gid="00000000000000c2", content_id=content_id, now_ms=2
                )
        elif condition == "uncleaned":
            await seed_attempt(state, "00000000000000c3", status=AttemptStatus.FAILED)
        assert await state.lifecycle._has_pending_work() is expected


@pytest.mark.parametrize("condition", ["live", "ingesting", "uncleaned"])
async def test_slow_mode_returns_to_fast_polling_when_work_appears(
    tmp_path: Path, condition: str
) -> None:
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        clock = FakeClock(100)
        state.lifecycle = make_lifecycle(state, clock_ms=clock)
        await poll_cycles_on_clock(state.lifecycle, clock, 3)
        assert state.backend.version_calls == 1, "慢速模式：首轮探测后 60 秒内不再探测"

        gid = {"live": "00000000000000d1", "ingesting": "00000000000000d2"}.get(condition)
        if condition == "live":
            await seed_attempt(state, cast(str, gid))
            state.backend.snapshots[cast(str, gid)] = observation(cast(str, gid), "active")
        elif condition == "ingesting":
            attempt_id = await seed_attempt(state, cast(str, gid))
            async with SQLiteUnitOfWork(state.database) as uow:
                content_id = await ContentRepository(uow.connection).create_object(
                    kind="file", digest="cd" * 32, size=3, storage_path="objects/file-ingest-2", now_ms=2
                )
                await DownloadRepository(uow.connection).begin_completion(
                    attempt_id, expected_gid=cast(str, gid), content_id=content_id, now_ms=2
                )
        else:
            failed_id = await seed_attempt(state, "00000000000000d3", status=AttemptStatus.FAILED)
        state.backend.version_calls = 0

        await poll_cycles_on_clock(state.lifecycle, clock, 1)
        if gid is not None:
            assert state.backend.snapshot_calls[-1] == gid, "出现 live/待入库任务后下一轮就恢复 tellStatus"
            assert state.backend.version_calls == 0
        else:
            assert state.backend.version_calls == 1, "未清理终态走常规轮：照常探测"
            async with SQLiteUnitOfWork(state.database) as uow:
                attempt = await DownloadRepository(uow.connection).get_attempt(failed_id)
            assert attempt.result_consumed_at_ms is not None, "常规轮内完成了终态清理"


async def test_restart_resumes_installed_completion_intent(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        entries = (ManifestEntry("file.bin", 3),)
        preparation = await state.store.collect(state.attempt_id, entries)
        async with SQLiteUnitOfWork(state.database) as uow:
            content_id = await ContentRepository(uow.connection).create_object(
                kind=preparation.identity.kind.value,
                digest=preparation.identity.digest,
                size=preparation.size,
                storage_path=preparation.storage_path,
                now_ms=2,
            )
            repository = DownloadRepository(uow.connection)
            await repository.begin_completion(
                state.attempt_id, expected_gid=GID, content_id=content_id, now_ms=2
            )
            await repository.record_manifest(state.attempt_id, entries=entries, now_ms=2)
        await state.store.install(state.attempt_id, preparation, entries)

        await state.database.close()
        state.database = SQLiteDatabase(tmp_path / "v2.db")
        restarted = make_lifecycle(state)
        assert await restarted.recover_ingestions() is True

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.completed_content_id == content_id
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0


@pytest.mark.parametrize("confirmed", ["paused", "waiting", "complete", "error"])
async def test_unpause_is_only_confirmed_by_a_fresh_followup_snapshot(
    tmp_path: Path, confirmed: str
) -> None:
    async with runtime(tmp_path) as state:
        if confirmed == "complete":
            put_download(state)
        state.backend.resume_status = confirmed
        state.backend.snapshots[GID] = observation(
            status="paused", files=manifest_files(("file.bin", 3))
        )
        await state.lifecycle.reconcile(observation(status="paused"))
        attempt, _, quota = await read(state)
        if confirmed == "paused":
            assert attempt.status is AttemptStatus.PAUSED
            assert attempt.error_code == ADMISSION_PAUSED
        elif confirmed == "waiting":
            assert attempt.status is AttemptStatus.WAITING
            assert attempt.error_code is None
        elif confirmed == "complete":
            assert attempt.status is AttemptStatus.COMPLETED
            assert quota.used_bytes == 3
        else:
            assert attempt.status is AttemptStatus.FAILED
            assert quota.reserved_bytes == 0


async def test_unpause_missing_snapshot_discards_observation_without_state_write(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        state.backend.resume_missing = True
        state.observations.put(observation(status="active"))
        await state.lifecycle.reconcile(observation(status="paused"))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert state.observations.get(GID) is None


async def test_metadata_parent_runs_without_payload_accounting_and_keeps_ownership(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path, kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED) as state:
        await state.lifecycle.reconcile(observation(status="active", total=None))
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.error_code == METADATA_ADMISSION_PAUSED
        assert quota.reserved_bytes == 0

        state.backend.snapshots[GID] = observation(status="paused", total=None)
        await state.lifecycle.reconcile(observation(status="paused", total=None))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.error_code == METADATA_ADMISSION_PAUSED


async def test_paused_admission_failure_does_not_send_unpause(tmp_path: Path) -> None:
    async with runtime(tmp_path, total=None, quota=2) as state:
        await state.lifecycle.reconcile(observation(status="paused", total=3))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert state.backend.unpause_calls == []
        assert state.backend.stop_calls == [GID]


async def test_paused_resume_checks_full_remaining_machine_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path, total=None, quota=100) as state:
        state.lifecycle.settings = lambda: SystemSettings(min_free_disk=0)
        monkeypatch.setattr(state.store, "machine_free_bytes", lambda: 2)

        await state.lifecycle.reconcile(observation(status="paused", total=3))

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == ErrorCode.PHYSICAL_SPACE_EXCEEDED.value
        assert quota.reserved_bytes == 0
        assert state.backend.unpause_calls == []


async def test_directory_completion_persists_entries_and_reuses_existing_content(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        source = state.root / str(state.attempt_id)
        (source / "nested").mkdir(parents=True)
        (source / "file.bin").write_bytes(b"abc")
        (source / "nested" / "child.bin").write_bytes(b"def")
        await state.lifecycle.reconcile(
            observation(
                status="complete",
                total=6,
                completed=6,
                files=manifest_files(("file.bin", 3), ("nested/child.bin", 3)),
            )
        )
        first, _, first_quota = await read(state)
        assert first.status is AttemptStatus.COMPLETED
        assert first_quota.used_bytes == 6
        async with SQLiteUnitOfWork(state.database) as uow:
            rows = (
                await uow.connection.execute(
                    select(content_entries.c.path)
                    .where(content_entries.c.content_id == first.completed_content_id)
                    .order_by(content_entries.c.path)
                )
            ).scalars().all()
            assert rows == ["file.bin", "nested", "nested/child.bin"]

            second_user = await AccountRepository(uow.connection).create_user(
                username="second", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=100, now_ms=2,
            )
            downloads = DownloadRepository(uow.connection)
            source_id = await downloads.create_source(
                kind="http", resource_key="http:other", payload_json="{}", options_json="{}",
                selected_file_indexes_json=None, display_name="copy", display_uri=None, now_ms=2,
            )
            second_id = await downloads.create_attempt(
                source_id=source_id, resource_key="http:other", gid=PAYLOAD_GID,
                total_length=6, physical_reserved_bytes=6, now_ms=2,
            )
            await downloads.mark_submitted(second_id)
            await downloads.create_subscription(
                attempt_id=second_id, user_id=second_user, reserved_bytes=6,
                display_name="copy", display_uri=None, now_ms=2,
            )
            await QuotaRepository(uow.connection).reserve(second_user, 6)
        duplicate = state.root / str(second_id)
        (duplicate / "nested").mkdir(parents=True)
        (duplicate / "file.bin").write_bytes(b"abc")
        (duplicate / "nested" / "child.bin").write_bytes(b"def")
        await state.lifecycle.reconcile(
            observation(
                PAYLOAD_GID,
                "complete",
                total=6,
                completed=6,
                files=manifest_files(("file.bin", 3), ("nested/child.bin", 3)),
            )
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            second = await DownloadRepository(uow.connection).get_attempt(second_id)
            assert second.completed_content_id == first.completed_content_id
            assert second.status is AttemptStatus.COMPLETED
            assert (await QuotaRepository(uow.connection).get(second_user)).used_bytes == 6
            assert (await uow.connection.execute(select(content_objects))).all().__len__() == 1
            assert not duplicate.exists()


async def test_existing_content_identity_conflict_is_not_overwritten(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        entries = (ManifestEntry("file.bin", 3),)
        preparation = await state.store.collect(state.attempt_id, entries)
        async with SQLiteUnitOfWork(state.database) as uow:
            await ContentRepository(uow.connection).create_object(
                kind="file", digest=preparation.identity.digest, size=99,
                storage_path="objects/conflict", now_ms=2,
            )
        with pytest.raises(DomainError) as caught:
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        assert caught.value.code is ErrorCode.INVALID_STATE
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.completed_content_id is None


async def test_unsafe_content_fails_without_leaking_a_user_file(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        source = state.root / str(state.attempt_id)
        source.mkdir()
        external = tmp_path / "external"
        external.write_bytes(b"abc")
        (source / "file.bin").symlink_to(external)
        await state.lifecycle.reconcile(
            observation(
                status="complete", completed=3, files=manifest_files(("file.bin", 3))
            )
        )
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert quota.reserved_bytes == 0
        assert not source.exists()
        assert external.read_bytes() == b"abc"


async def test_cleanup_failure_is_retried_and_handoff_parent_cleanup_is_nonfatal(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        state.backend.remove_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError):
            await state.lifecycle.reconcile(observation(status="error"))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.result_consumed_at_ms is None
        assert await state.lifecycle.cleanup_terminal() is False
        state.backend.remove_error = None
        assert await state.lifecycle.cleanup_terminal() is True
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms == 100

    async with runtime(tmp_path / "handoff", kind="magnet", total=None, pause_code=METADATA_ADMISSION_PAUSED) as state:
        state.backend.remove_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        state.backend.snapshots[PAYLOAD_GID] = observation(PAYLOAD_GID, "active")
        await state.lifecycle.reconcile(
            observation(status="complete", total=0, followed_by=(PAYLOAD_GID,))
        )
        attempt, _, _ = await read(state)
        assert attempt.gid == PAYLOAD_GID
        assert attempt.status is AttemptStatus.ACTIVE


async def test_recovery_failure_is_retained_and_stale_completion_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        preparation = put_download(state)
        entries = (ManifestEntry("file.bin", 3),)
        collected = await state.store.collect(state.attempt_id, entries)
        async with SQLiteUnitOfWork(state.database) as uow:
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file", digest=collected.identity.digest, size=3,
                storage_path=collected.storage_path, now_ms=2,
            )
            repository = DownloadRepository(uow.connection)
            await repository.begin_completion(
                state.attempt_id, expected_gid=GID, content_id=content_id, now_ms=2
            )
            await repository.record_manifest(state.attempt_id, entries=entries, now_ms=2)
        import shutil
        shutil.rmtree(preparation)
        assert await state.lifecycle.recover_ingestions() is False
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED

        put_download(state)
        async def stale(*args: object, **kwargs: object) -> bool:
            raise DomainError(ErrorCode.STALE_EVENT, "stale")
        monkeypatch.setattr(DownloadRepository, "finalize_completion", stale)
        await state.lifecycle.reconcile(
            observation(
                status="complete", completed=3, files=manifest_files(("file.bin", 3))
            )
        )
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert state.observations.get(GID) is None


async def test_notification_missing_failure_and_success_share_the_same_reconciler(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        state.observations.put(observation(status="active"))
        await state.lifecycle._on_gid(GID)
        assert state.observations.get(GID) is None

        state.backend.snapshots[GID] = observation(status="active")
        await state.lifecycle._on_gid(GID)
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE

        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await state.lifecycle._on_gid(GID)
        assert state.observations.get(GID) is None


async def test_notification_for_an_unmanaged_gid_never_asks_aria2(tmp_path: Path) -> None:
    """未知 GID（不是本平台的 attempt）直接忽略：没有 attempt 就没有相对路径的基准目录。"""
    async with runtime(tmp_path) as state:
        state.backend.snapshots["unmanaged"] = observation("unmanaged", "active")

        await state.lifecycle._on_gid("unmanaged")

        assert state.backend.snapshot_calls == []
        assert state.observations.get("unmanaged") is None


async def test_missing_gid_requires_grace_and_a_second_missing_snapshot(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]

        assert await state.lifecycle.reconcile_live() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert quota.reserved_bytes == 3

        now[0] += 9_999
        assert await state.lifecycle.reconcile_live() is False
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED

        now[0] += 1
        assert await state.lifecycle.reconcile_live() is False
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "aria2_gid_missing"
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.reserved_bytes == 0


async def test_missing_gid_query_errors_do_not_start_or_confirm_failure(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")

        assert await state.lifecycle.reconcile_live() is False
        now[0] += 60_000
        state.backend.snapshot_errors.clear()
        assert await state.lifecycle.reconcile_live() is False
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED

        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        now[0] += 10_000
        assert await state.lifecycle.reconcile_live() is False
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.QUEUED


# --- 回归 V21（R1/R2）：secret 配错期间 snapshot 抛 RPC_UNAVAILABLE，宽限不得启动也不得确认缺失， ---
# --- attempt 的状态与暂停码不动、目录不删；secret 修正后下一轮正常推进。 ---
async def test_unauthorized_snapshot_error_keeps_attempt_live_and_resumes_after_fix(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        task_dir = put_download(state)
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")

        assert await state.lifecycle.reconcile_live() is False
        now[0] += 60_000  # 远超 missing_grace_ms
        assert await state.lifecycle.reconcile_live() is False
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.error_code == ADMISSION_PAUSED
        assert task.subscription_status is SubscriptionStatus.QUEUED
        assert quota.reserved_bytes == 3
        assert state.lifecycle._missing_since == {}
        assert task_dir.exists()

        state.backend.snapshot_errors.clear()
        state.backend.snapshots[GID] = observation(status="active")
        assert await state.lifecycle.reconcile_live() is True
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert state.lifecycle._missing_since == {}
        assert task_dir.exists()


# --- 回归 V21（R5）：secret 配错期间 remove_result 抛 RPC_UNAVAILABLE，终态清理不得记 consumed， ---
# --- 下一轮重试；secret 修正后才完成收尾。 ---
async def test_terminal_cleanup_retries_remove_result_after_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumed: list[int] = []
    original = DownloadRepository.finish_terminal_cleanup

    async def record(self: DownloadRepository, attempt_id: int, **kwargs: object) -> None:
        consumed.append(attempt_id)
        await original(self, attempt_id, **kwargs)

    monkeypatch.setattr(DownloadRepository, "finish_terminal_cleanup", record)
    async with runtime(tmp_path) as state:
        put_download(state)
        state.backend.remove_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError):
            await state.lifecycle.reconcile(observation(status="error"))
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.result_consumed_at_ms is None
        assert consumed == []
        assert not (state.root / str(state.attempt_id)).exists()  # 目录第一轮已删，aria2 侧结果未被当成已删除

        assert await state.lifecycle.cleanup_terminal() is False
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms is None
        assert consumed == []
        assert state.backend.remove_calls == [GID, GID]

        state.backend.remove_error = None
        assert await state.lifecycle.cleanup_terminal() is True
        assert consumed == [state.attempt_id]
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms == 100
        assert state.backend.remove_calls == [GID, GID, GID]


async def test_ingestion_started_before_collect_and_missing_gid_recovers_after_restart(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        original_collect = state.store.collect

        async def collect_failed(attempt_id: int, manifest: object) -> object:
            raise OSError("collect offline")

        state.store.collect = collect_failed  # type: ignore[method-assign]
        with pytest.raises(OSError, match="collect offline"):
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        attempt, _, _ = await read(state)
        assert attempt.ingestion_started_at_ms == 100
        assert attempt.completed_content_id is None

        state.store.collect = original_collect  # type: ignore[method-assign]
        await state.database.close()
        state.database = SQLiteDatabase(tmp_path / "v2.db")
        restarted = make_lifecycle(state)
        now = [100]
        restarted.clock_ms = lambda: now[0]
        restarted.ingestion_timeout_ms = 10

        assert await restarted.reconcile_live() is False
        now[0] += 10_000
        assert await restarted.reconcile_live() is False
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.ingestion_started_at_ms == 100
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0


@pytest.mark.parametrize("stage", ["collect", "install", "finalize"])
async def test_persistent_ingestion_failure_times_out_without_resetting_age(
    tmp_path: Path, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path / stage) as state:
        put_download(state)

        async def failed(*args: object, **kwargs: object) -> object:
            raise OSError(f"{stage} offline")

        if stage in {"collect", "install"}:
            monkeypatch.setattr(state.store, stage, failed)
        else:
            monkeypatch.setattr(DownloadRepository, "finalize_completion", failed)
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        state.lifecycle.ingestion_timeout_ms = 10_000
        with pytest.raises(OSError, match=f"{stage} offline"):
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        first, _, _ = await read(state)

        now[0] += 9_999
        assert await state.lifecycle.recover_ingestions() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.ingestion_started_at_ms == first.ingestion_started_at_ms
        assert quota.reserved_bytes == 3

        now[0] += 1
        assert await state.lifecycle.recover_ingestions() is False
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "ingestion_timeout"
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert quota.reserved_bytes == 0


@pytest.mark.parametrize("late_status", ["active", "error"])
async def test_ingestion_intent_wins_over_late_non_completion_snapshots(
    tmp_path: Path, late_status: str
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        original_collect = state.store.collect

        async def collect_failed(attempt_id: int, manifest: object) -> object:
            raise OSError("collect offline")

        state.store.collect = collect_failed  # type: ignore[method-assign]
        with pytest.raises(OSError, match="collect offline"):
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        state.store.collect = original_collect  # type: ignore[method-assign]

        await state.lifecycle.reconcile(observation(status=late_status, completed=3))
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 3


async def test_ingestion_timeout_cleanup_failure_remains_retryable(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)

        async def collect_failed(attempt_id: int, manifest: object) -> object:
            raise OSError("collect offline")

        state.store.collect = collect_failed  # type: ignore[method-assign]
        with pytest.raises(OSError, match="collect offline"):
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        now[0] += 60_000
        state.backend.remove_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")

        assert await state.lifecycle.recover_ingestions() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "ingestion_timeout"
        assert attempt.result_consumed_at_ms is None
        assert quota.reserved_bytes == 0

        state.backend.remove_error = None
        assert await state.lifecycle.cleanup_terminal() is True
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms == now[0]


async def test_polling_recovers_pending_ingestion_before_sleeping(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        original_collect = state.store.collect

        async def collect_failed(attempt_id: int, manifest: object) -> object:
            raise OSError("collect offline")

        state.store.collect = collect_failed  # type: ignore[method-assign]
        with pytest.raises(OSError, match="collect offline"):
            await state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        state.store.collect = original_collect  # type: ignore[method-assign]

        async def stop(delay: float) -> None:
            raise asyncio.CancelledError

        state.lifecycle.sleep = stop
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_polling()
        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED


@pytest.mark.parametrize(
    ("kind", "pause_code"),
    [
        ("http", ADMISSION_PAUSED),
        ("magnet", METADATA_ADMISSION_PAUSED),
    ],
)
async def test_followed_by_handoff_completes_actual_payload(
    tmp_path: Path, kind: str, pause_code: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with runtime(tmp_path, kind=kind, total=None, pause_code=pause_code) as state:
        state.backend.snapshots[PAYLOAD_GID] = observation(PAYLOAD_GID, "paused")
        await state.lifecycle.reconcile(
            observation(status="complete", total=0, followed_by=(PAYLOAD_GID,))
        )
        put_download(state)
        await state.lifecycle.reconcile(
            observation(
                PAYLOAD_GID,
                "complete",
                completed=3,
                files=manifest_files(("file.bin", 3)),
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.gid == PAYLOAD_GID
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
            assert content.digest == hashlib.sha256(b"abc").hexdigest()
        assert ("升级前 HTTP 任务仍由 aria2 自动跟随" in caplog.text) is (kind == "http")


async def test_missing_gid_recheck_uses_a_valid_second_snapshot(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        original = state.backend.snapshot
        calls = 0

        async def snapshots(*, gid: str, attempt_id: int) -> DownloadObservation | None:
            nonlocal calls
            calls += 1
            if calls == 3:
                state.backend.snapshots[GID] = observation(status="active")
            return await original(gid=gid, attempt_id=attempt_id)

        state.backend.snapshot = snapshots  # type: ignore[method-assign]
        assert await state.lifecycle.reconcile_live() is False
        now[0] += 10_000
        assert await state.lifecycle.reconcile_live() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert quota.reserved_bytes == 3
        assert calls == 3


async def test_missing_gid_recheck_transport_error_is_not_terminal(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        await state.lifecycle.reconcile_live()
        calls = 0

        async def snapshots(*, gid: str, attempt_id: int) -> DownloadObservation | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
            return None

        state.backend.snapshot = snapshots  # type: ignore[method-assign]
        now[0] += 10_000
        assert await state.lifecycle.reconcile_live() is False
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert quota.reserved_bytes == 3
        assert calls == 2


async def test_missing_failure_uses_the_lifecycle_broadcast_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        broadcasts: list[int] = []

        async def record(attempt_id: int) -> None:
            broadcasts.append(attempt_id)

        monkeypatch.setattr(state.lifecycle, "_broadcast_attempt", record)
        await state.lifecycle.reconcile_live()
        assert broadcasts == []
        now[0] += 10_000
        await state.lifecycle.reconcile_live()
        assert broadcasts == [state.attempt_id]


async def test_missing_recheck_does_not_overwrite_a_terminal_attempt(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        original = state.backend.snapshot
        calls = 0

        async def snapshots(*, gid: str, attempt_id: int) -> DownloadObservation | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                async with SQLiteUnitOfWork(state.database) as uow:
                    await DownloadRepository(uow.connection).fail_attempt(
                        state.attempt_id, error_code="cancelled_elsewhere", now_ms=now[0]
                    )
            return await original(gid=gid, attempt_id=attempt_id)

        state.backend.snapshot = snapshots  # type: ignore[method-assign]
        await state.lifecycle.reconcile_live()
        now[0] += 10_000
        await state.lifecycle.reconcile_live()
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "cancelled_elsewhere"
        assert quota.reserved_bytes == 0


async def test_ingestion_recovery_rereads_a_terminal_candidate_under_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )
        listed = asyncio.Event()
        original = DownloadRepository.list_completion_intents

        async def list_candidates(repository: DownloadRepository):
            attempts = await original(repository)
            listed.set()
            return attempts

        monkeypatch.setattr(DownloadRepository, "list_completion_intents", list_candidates)
        lock = state.lifecycle._locks.setdefault(state.attempt_id, asyncio.Lock())
        await lock.acquire()
        recovering = asyncio.create_task(state.lifecycle.recover_ingestions())
        await listed.wait()
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).fail_attempt(
                state.attempt_id, error_code="failed_elsewhere", now_ms=101
            )
        lock.release()

        assert await recovering is True
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "failed_elsewhere"
        assert quota.reserved_bytes == 0


async def test_listener_clean_disconnect_also_reconnects(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        state.backend.listen_returns = True
        async def stop(delay: float) -> None:
            raise asyncio.CancelledError
        state.lifecycle.sleep = stop
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_listener()


async def test_listener_resets_backoff_once_peer_closes_a_connected_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 失败、失败、对端关闭、失败：前两轮退避 1→2→4，对端关闭后归零，第四轮回 1。
    async with runtime(tmp_path) as state:
        delays: list[float] = []
        outcomes = iter([False, False, True, False])

        async def flaky_listen(on_gid: object) -> None:
            if next(outcomes):
                return
            raise DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")

        async def stop_after_four(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 4:
                raise asyncio.CancelledError

        monkeypatch.setattr(state.backend, "listen", flaky_listen)
        state.lifecycle.sleep = stop_after_four
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_listener()
        assert delays == [1.5, 2.5, 1.5, 2.5]


async def test_stale_lock_read_and_unapplied_snapshot_never_update_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        state.observations.put(observation(status="active"))
        original = DownloadRepository.get_attempt
        async def changed(self: DownloadRepository, attempt_id: int):
            attempt = await original(self, attempt_id)
            from dataclasses import replace
            return replace(attempt, gid="different")
        monkeypatch.setattr(DownloadRepository, "get_attempt", changed)
        await state.lifecycle.reconcile(observation(status="paused"))
        assert state.observations.get(GID) is None

    async with runtime(tmp_path / "not-applied") as state:
        async def not_applied(*args: object, **kwargs: object) -> bool:
            return False
        monkeypatch.setattr(DownloadRepository, "apply_observation", not_applied)
        await state.lifecycle.reconcile(observation(status="active"))
        assert state.observations.get(GID) is None


# --- 回归（D2）：建立意图前取消必须回滚 content/entries 与完成意图，且不再 install ---
async def test_cancel_before_completion_intent_rolls_back_content_and_stops_install(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        original_collect = state.store.collect
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated_collect(attempt_id: int, manifest: object):
            entered.set()
            await release.wait()
            return await original_collect(attempt_id, manifest)

        state.store.collect = gated_collect  # type: ignore[method-assign]
        completing = asyncio.create_task(
            state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        )
        await entered.wait()
        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            cancellation = await repository.cancel_subscription(
                user_id=state.user_id, task_id=state.task_id, now_ms=101
            )
            await repository.mark_stop_confirmed(cancellation.attempt_id)
        release.set()
        await completing

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.CANCELLED
        assert task.subscription_status is SubscriptionStatus.CANCELLED
        assert quota.reserved_bytes == 0
        assert attempt.completed_content_id is None
        async with SQLiteUnitOfWork(state.database) as uow:
            rows = (await uow.connection.execute(select(content_objects))).all()
        assert rows == []
        assert not (state.root / "objects").exists()
        assert not (state.root / ".ingest").exists(), "入库没开始就不该有暂存目录"


# --- 回归（D3/D4）：安装期间取消（停止已确认）在 install 返回后必须原子终态完成 ---
async def test_cancel_during_install_reclaims_orphan_content_after_install_returns(
    tmp_path: Path,
) -> None:
    from aria2deck.domain.content import ContentDeletionState

    async with runtime(tmp_path) as state:
        put_download(state)
        original_install = state.store.install
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated_install(attempt_id: int, preparation: object, manifest: object):
            entered.set()
            await release.wait()
            return await original_install(attempt_id, preparation, manifest)

        state.store.install = gated_install  # type: ignore[method-assign]
        completing = asyncio.create_task(
            state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        )
        await entered.wait()
        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            cancellation = await repository.cancel_subscription(
                user_id=state.user_id, task_id=state.task_id, now_ms=101
            )
            await repository.mark_stop_confirmed(cancellation.attempt_id)
        release.set()
        await completing

        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.CANCELLED
        assert quota.reserved_bytes == 0
        assert attempt.result_consumed_at_ms is not None
        assert attempt.completed_content_id is not None
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
        assert content.deletion_state is ContentDeletionState.PENDING_DELETE


# --- 回归（D3）：停止未确认期间不清理、不认领；确认后由终态清理链完成认领 ---
async def test_uncertain_stop_waits_for_confirmation_before_reclaim(tmp_path: Path) -> None:
    from aria2deck.domain.content import ContentDeletionState

    async with runtime(tmp_path) as state:
        put_download(state)
        original_install = state.store.install
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated_install(attempt_id: int, preparation: object, manifest: object):
            entered.set()
            await release.wait()
            return await original_install(attempt_id, preparation, manifest)

        state.store.install = gated_install  # type: ignore[method-assign]
        completing = asyncio.create_task(
            state.lifecycle.reconcile(
                observation(
                    status="complete", completed=3, files=manifest_files(("file.bin", 3))
                )
            )
        )
        await entered.wait()
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).cancel_subscription(
                user_id=state.user_id, task_id=state.task_id, now_ms=101
            )
        release.set()
        await completing

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.CANCELLED
        assert attempt.submission_state == "uncertain"
        assert attempt.result_consumed_at_ms is None

        assert await state.lifecycle.cleanup_terminal() is True
        uncertain, _, _ = await read(state)
        assert uncertain.result_consumed_at_ms is None  # 未确认：不清理、不认领、不标 consumed

        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).confirm_stopped_gid(GID)
        assert await state.lifecycle.cleanup_terminal() is True
        confirmed, _, _ = await read(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                confirmed.completed_content_id
            )
        assert content.deletion_state is ContentDeletionState.PENDING_DELETE


# --- 回归（D6）：cleanup_terminal 必须与 reconcile/recover_ingestions 共用 attempt 锁 ---
async def test_cleanup_terminal_waits_for_the_attempt_lock_instead_of_racing(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).fail_attempt(
                state.attempt_id, error_code="failed", now_ms=101
            )
        lock = state.lifecycle._locks.setdefault(state.attempt_id, asyncio.Lock())
        await lock.acquire()
        cleaning = asyncio.create_task(state.lifecycle.cleanup_terminal())
        # attempt 锁被占（如 install 进行中）时，终态清理必须等待，不得与安装并发触碰同一目录。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while not cleaning.done() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert not cleaning.done()  # 修复前：不取 attempt 锁，清理直接完成

        lock.release()
        assert await cleaning is True
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms is not None
        assert not (state.root / str(state.attempt_id)).exists()
        assert state.backend.remove_calls == [GID]


# --- 回归（D4/R4）：建立意图遇 STALE 时，若最新 attempt 的 GID 已变化（如 Magnet ---
# --- handoff 换 GID）或仍 live，必须保留原异常向上传播，而不是吞成清理。 ---
async def test_stale_ingest_abort_reraises_when_gid_changed(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            stale_snapshot = await DownloadRepository(uow.connection).get_attempt(
                state.attempt_id
            )
        # 模拟 handoff：DB 中 GID 已换新，完成事件携带的还是旧 GID 快照。
        async with SQLiteUnitOfWork(state.database) as uow:
            await uow.connection.execute(
                text("UPDATE download_attempts SET gid = 'newgid-handoff' WHERE id = :id"),
                {"id": state.attempt_id},
            )
        error = DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧完成事件")
        with pytest.raises(DomainError) as caught:
            await state.lifecycle._abort_stale_ingest(stale_snapshot, error)
        assert caught.value is error  # 原异常保留，不按取消清理


async def test_stale_ingest_abort_reraises_when_attempt_still_live(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            stale_snapshot = await DownloadRepository(uow.connection).get_attempt(
                state.attempt_id
            )
        # 并发交错：事件处理期间 attempt 仍是 live（未完成取消）。
        error = DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧完成事件")
        with pytest.raises(DomainError) as caught:
            await state.lifecycle._abort_stale_ingest(stale_snapshot, error)
        assert caught.value is error
        # 未按取消清理：consumed 未写、aria2 结果未删。
        attempt, _, _ = await read(state)
        assert attempt.result_consumed_at_ms is None
        assert state.backend.remove_calls == []


async def test_actual_size_settlement_uses_content_size_not_declared_total(
    tmp_path: Path,
) -> None:
    """R4 回归锁定：声明 3 字节但实际入库 5 字节时，按实际大小记账。"""

    async with runtime(tmp_path, total=3, quota=100) as state:
        put_download(state, b"abcde")
        complete = DownloadObservation(
            gid=GID,
            observed_at_ms=100,
            status="complete",
            download_speed=0,
            upload_speed=0,
            peer_count=0,
            connection_count=0,
            total_length=3,
            completed_length=3,
            followed_by=(),
            files=manifest_files(("file.bin", 5)),
        )
        await state.lifecycle.reconcile(complete)

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert quota.used_bytes == 5
        assert quota.reserved_bytes == 0
        assert task.subscription_status is SubscriptionStatus.COMPLETED


async def test_actual_size_over_quota_fails_cleans_and_keeps_accounting_legal(
    tmp_path: Path,
) -> None:
    """R4/R5：实测超出剩余配额 → 任务失败、预留释放、用量不增、磁盘不残留。"""

    async with runtime(tmp_path, total=3, quota=4) as state:
        source = put_download(state, b"abcde")
        complete = DownloadObservation(
            gid=GID,
            observed_at_ms=100,
            status="complete",
            download_speed=0,
            upload_speed=0,
            peer_count=0,
            connection_count=0,
            total_length=3,
            completed_length=3,
            followed_by=(),
            files=manifest_files(("file.bin", 5)),
        )
        await state.lifecycle.reconcile(complete)

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == ErrorCode.QUOTA_EXCEEDED.value
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert task.reserved_bytes == 0
        assert quota.used_bytes == 0
        assert quota.reserved_bytes == 0
        assert not source.exists()
        # 超额失败不留下任何用户文件引用
        async with SQLiteUnitOfWork(state.database) as uow:
            owned = (
                await uow.connection.execute(
                    select(user_files.c.id).where(user_files.c.user_id == state.user_id)
                )
            ).all()
        assert owned == []


INFO_HASH = "ab" * 20
MAGNET_URI = f"magnet:?xt=urn:btih:{INFO_HASH}"


def named_observation(name: str | None, *, status: str = "active") -> DownloadObservation:
    return dataclass_replace(observation(status=status, total=None), name=name)


async def test_magnet_hash_fallback_name_is_replaced_by_the_seeded_name(tmp_path: Path) -> None:
    """缺陷 2：无 dn 磁力任务元数据到达后，哈希名自动变成种子真名（三端同源）。"""
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name=INFO_HASH,
        display_uri=MAGNET_URI,
    ) as state:
        await state.lifecycle.reconcile(named_observation("Big Buck Bunny"))

        _, task, _ = await read(state)
        assert task.name == "Big Buck Bunny"
        projection = TaskProjector(
            observations=state.observations, clock_ms=lambda: 100
        ).project(task)
        assert projection.name == "Big Buck Bunny"
        payload = tell_status_payload(projection, "g")
        files = payload["files"]
        assert isinstance(files, list)
        assert files[0]["path"] == "./Big Buck Bunny", "RPC files[0].path 与 REST name 同步"

        # 重复观测同名是幂等的（不会反复改 updated_at_ms 造出重复推送）。
        await state.lifecycle.reconcile(named_observation("Big Buck Bunny"))
        _, again, _ = await read(state)
        assert again.name == "Big Buck Bunny"


async def test_user_supplied_display_name_is_never_overwritten(tmp_path: Path) -> None:
    """out 自定义名（以及任何非哈希兜底名）不参与改名。"""
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name="my-own-name.mkv",
        display_uri=MAGNET_URI,
    ) as state:
        await state.lifecycle.reconcile(named_observation("Big Buck Bunny"))

        _, task, _ = await read(state)
        assert task.name == "my-own-name.mkv"


async def test_observation_without_name_keeps_the_fallback_name(tmp_path: Path) -> None:
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name=INFO_HASH,
        display_uri=MAGNET_URI,
    ) as state:
        await state.lifecycle.reconcile(named_observation(None))

        _, task, _ = await read(state)
        assert task.name == INFO_HASH


async def test_rename_happens_before_ingestion_so_the_file_gets_the_real_name(
    tmp_path: Path,
) -> None:
    """入库文件名取的是订阅显示名：改名的挂载点必须在终态处理之前。"""
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name=INFO_HASH,
        display_uri=MAGNET_URI,
    ) as state:
        put_download(state)
        await state.lifecycle.reconcile(
            dataclass_replace(
                named_observation("Big Buck Bunny"),
                status="complete",
                files=manifest_files(("file.bin", 3)),
            )
        )

        attempt, task, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.name == "Big Buck Bunny"
        async with SQLiteUnitOfWork(state.database) as uow:
            rows = (
                await uow.connection.execute(
                    select(user_files).where(user_files.c.user_id == state.user_id)
                )
            ).all()
        assert [row.display_name for row in rows] == ["Big Buck Bunny"]


async def test_magnet_adopting_an_existing_name_gets_a_suffix_and_completes(
    tmp_path: Path,
) -> None:
    """回归（B3）：已有不同内容 Movie.mkv 时，无 dn/out 磁力采用同名应得到 Movie (2).mkv 并正常完成。

    修复前：改名直接批量 UPDATE，入库时 user_files 撞 UNIQUE(user_id, display_name)，
    共享 attempt 被判 duplicate_resource 并清理，新下载目录被删，原文件保留。
    """
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name=INFO_HASH,
        display_uri=MAGNET_URI,
    ) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            content = ContentRepository(uow.connection)
            existing_id = await content.create_object(
                kind="file", digest="cd" * 32, size=4, storage_path="objects/other-movie", now_ms=1
            )
            await content.add_user_file(
                user_id=state.user_id, content_id=existing_id, display_name="Movie.mkv", now_ms=1
            )
        put_download(state)
        await state.lifecycle.reconcile(
            dataclass_replace(
                named_observation("Movie.mkv"),
                status="complete",
                files=manifest_files(("file.bin", 3)),
            )
        )

        attempt, task, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.error_code is None
        assert task.name == "Movie (2).mkv"
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert task.completed_content_id is not None
        async with SQLiteUnitOfWork(state.database) as uow:
            rows = (
                await uow.connection.execute(
                    select(user_files).where(user_files.c.user_id == state.user_id)
                )
            ).all()
        assert [row.display_name for row in rows] == ["Movie.mkv", "Movie (2).mkv"]
        assert {row.content_id for row in rows} == {existing_id, task.completed_content_id}


async def test_magnet_name_adoption_allocates_per_subscriber(tmp_path: Path) -> None:
    """共享 attempt 的订阅者各自按占用集分配：后缀独立递增，重复快照幂等，没有连带失败。"""
    async with runtime(
        tmp_path,
        kind="magnet",
        total=None,
        pause_code=None,
        display_name=INFO_HASH,
        display_uri=MAGNET_URI,
    ) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            second_user = await AccountRepository(uow.connection).create_user(
                username="second",
                password_hash="ab" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=100,
                now_ms=1,
            )
            await DownloadRepository(uow.connection).create_subscription(
                attempt_id=state.attempt_id,
                user_id=second_user,
                reserved_bytes=0,
                display_name=INFO_HASH,
                display_uri=MAGNET_URI,
                now_ms=1,
            )
            content = ContentRepository(uow.connection)
            for index, (user_id, name) in enumerate(
                (
                    (state.user_id, "Movie.mkv"),
                    (second_user, "Movie.mkv"),
                    (second_user, "Movie (2).mkv"),
                )
            ):
                content_id = await content.create_object(
                    kind="file",
                    digest=f"{index:064x}",
                    size=1,
                    storage_path=f"objects/owned-{index}",
                    now_ms=1,
                )
                await content.add_user_file(
                    user_id=user_id, content_id=content_id, display_name=name, now_ms=1
                )
        put_download(state)
        complete = dataclass_replace(
            named_observation("Movie.mkv"), status="complete", files=manifest_files(("file.bin", 3))
        )
        await state.lifecycle.reconcile(complete)

        attempt, _, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert attempt.error_code is None
        async with SQLiteUnitOfWork(state.database) as uow:
            subscriptions = (
                await uow.connection.execute(
                    select(task_subscriptions)
                    .where(task_subscriptions.c.attempt_id == state.attempt_id)
                    .order_by(task_subscriptions.c.id)
                )
            ).all()
            owned = (
                await uow.connection.execute(
                    select(user_files).order_by(user_files.c.id)
                )
            ).all()
        assert [row.display_name for row in subscriptions] == ["Movie (2).mkv", "Movie (3).mkv"]
        assert [row.display_name for row in owned] == [
            "Movie.mkv",
            "Movie.mkv",
            "Movie (2).mkv",
            "Movie (2).mkv",
            "Movie (3).mkv",
        ]
        assert {row.status for row in subscriptions} == {SubscriptionStatus.COMPLETED}


# ---------- B5：标记删除的旧代际不阻塞新下载入库 ----------


def _generation_file(identity: ContentIdentity, attempt_id: int) -> str:
    return canonical_storage_path(
        identity.kind, identity.digest, generation=download_generation(attempt_id)
    )


def _content_bytes(root: Path, storage_path: str) -> bytes:
    target = root / storage_path
    if target.is_dir():
        return (target / "bundle" / "file.bin").read_bytes()
    return target.read_bytes()


async def seed_retired_predecessor(
    state: Runtime, identity: ContentIdentity, *, tombstone: bool
) -> int:
    """在无代际规范位放一份同身份旧内容并认领删除，模拟“引用删光后删除尚未完成”。"""
    kind = identity.kind
    digest = identity.digest
    legacy = canonical_storage_path(kind, digest)
    target = state.root / legacy
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind is ContentKind.FILE:
        target.write_bytes(b"abc")
    else:
        (target / "bundle").mkdir(parents=True)
        (target / "bundle" / "file.bin").write_bytes(b"abc")
    async with SQLiteUnitOfWork(state.database) as uow:
        content = ContentRepository(uow.connection)
        old_id = await content.create_object(
            kind=kind.value, digest=digest, size=3, storage_path=legacy, now_ms=1
        )
        assert await content.claim_orphan_delete(
            old_id, now_ms=1, lease_owner="content-deletion", lease_ttl_ms=300_000
        )
        if tombstone:
            assert await content.write_tombstone(old_id, owner="content-deletion", now_ms=2)
        # 下载交接期限推到一小时后：pending_delete 期间删除 worker 不会推进物理删除。
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET next_delete_attempt_at_ms = :deadline WHERE id = :id"
            ),
            {"deadline": 4_000_000, "id": old_id},
        )
    return old_id


async def content_rows_by_digest(state: Runtime, digest: str) -> list[tuple[str, str]]:
    async with SQLiteUnitOfWork(state.database) as uow:
        rows = (
            await uow.connection.execute(
                select(
                    content_objects.c.storage_path, content_objects.c.deletion_state
                ).where(content_objects.c.digest == digest)
            )
        ).all()
    return sorted((str(row.storage_path), str(row.deletion_state)) for row in rows)


@pytest.mark.parametrize(
    ("kind", "tombstone"),
    [("http", False), ("http", True), ("torrent", False), ("torrent", True)],
)
async def test_pending_delete_predecessor_does_not_block_ingestion(
    tmp_path: Path, kind: str, tombstone: bool
) -> None:
    """旧对象处于 pending_delete/tombstoned 且删除被推迟：新下载仍收集、安装、完成，不超时。"""
    async with runtime(tmp_path, kind=kind) as state:
        manifest = (("bundle/file.bin", 3),) if kind == "torrent" else (("file.bin", 3),)
        if kind == "torrent":
            directory = state.root / str(state.attempt_id) / "bundle"
            directory.mkdir(parents=True)
            (directory / "file.bin").write_bytes(b"abc")
        else:
            put_download(state)
        entries = tuple(ManifestEntry(path, size) for path, size in manifest)
        identity = (await state.store.collect(state.attempt_id, entries)).identity
        old_id = await seed_retired_predecessor(state, identity, tombstone=tombstone)
        now = [100]
        state.lifecycle.clock_ms = lambda: now[0]
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(*manifest)
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).start_ingestion(
                state.attempt_id, expected_gid=GID, now_ms=100
            )

        for _ in range(3):
            # 每轮都已超过 ingestion_timeout_ms（60 秒）：旧代际未删完也不得判死。
            now[0] += 30_000
            assert await state.lifecycle.recover_ingestions() is True

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        generation = _generation_file(identity, state.attempt_id)
        assert _content_bytes(state.root, generation) == b"abc"
        assert _content_bytes(state.root, canonical_storage_path(identity.kind, identity.digest)) == b"abc", "旧代际字节仍在"
        retired_state = "tombstoned" if tombstone else "pending_delete"
        assert await content_rows_by_digest(state, identity.digest) == [
            (canonical_storage_path(identity.kind, identity.digest), retired_state),
            (generation, "active"),
        ]
        assert attempt.completed_content_id != old_id
        # 机器口径按磁盘实际占用计两份；用户配额只按新引用结算一份。
        assert state.store.download_used_bytes() == 6
        assert (quota.used_bytes, quota.reserved_bytes) == (3, 0)


@pytest.mark.parametrize("stop_after", ["create_object", "install"])
async def test_ingestion_resumes_the_persisted_generation_path_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_after: str
) -> None:
    """建行后、安装后两个重启点：新实例沿持久化的代际路径恢复，不重复建行、不留新路径。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        entries = (ManifestEntry("file.bin", 3),)
        identity = (await state.store.collect(state.attempt_id, entries)).identity
        await seed_retired_predecessor(state, identity, tombstone=False)
        generation = _generation_file(identity, state.attempt_id)
        snapshot = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        if stop_after == "create_object":
            real_install = state.store.install

            async def crashed_install(*args: object, **kwargs: object) -> None:
                raise RuntimeError("crash before install")

            monkeypatch.setattr(state.store, "install", crashed_install)
        else:
            real_finalize = DownloadRepository.finalize_completion

            async def crashed_finalize(self: DownloadRepository, *args: object, **kwargs: object) -> bool:
                raise RuntimeError("crash after install")

            monkeypatch.setattr(DownloadRepository, "finalize_completion", crashed_finalize)
        with pytest.raises(RuntimeError):
            await state.lifecycle.reconcile(snapshot)
        if stop_after == "create_object":
            assert not (state.root / generation).exists()
            monkeypatch.setattr(state.store, "install", real_install)
        else:
            assert (state.root / generation).read_bytes() == b"abc"
            monkeypatch.setattr(DownloadRepository, "finalize_completion", real_finalize)

        await state.database.close()
        state.database = SQLiteDatabase(tmp_path / "v2.db")
        restarted = make_lifecycle(state)
        assert await restarted.recover_ingestions() is True

        attempt, task, _ = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert await content_rows_by_digest(state, identity.digest) == [
            (canonical_storage_path(identity.kind, identity.digest), "pending_delete"),
            (generation, "active"),
        ]
        assert sorted(
            path.relative_to(state.root).as_posix() for path in (state.root / "objects").iterdir()
        ) == [canonical_storage_path(identity.kind, identity.digest), generation]


# --- A4：解析卸载期间生命周期轮询与健康检查仍可推进（A1 集成前的替代验收） ---


async def test_parse_offload_polling_reconcile_and_health_live_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """种子重试的解析阻塞在线程里时，同一事件循环内的 reconcile_live 与 /api/health/live 仍返回。"""
    from tests.application.test_download_command_edges import runtime

    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        created = await service.create_torrent(
            user_id=user_id, payload_base64=make_torrent(), selected_file_indexes=None
        )
        live = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/live")]
        )
        async with service.uow_factory() as uow:
            from sqlalchemy import update

            from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

            repo = DownloadRepository(uow.connection)
            live_gid = (await repo.get_attempt(live[0].attempt_id)).gid
            await uow.connection.execute(
                update(download_attempts).where(download_attempts.c.id == created.attempt_id)
                .values(status=AttemptStatus.FAILED, finished_at_ms=2)
            )
            await uow.connection.execute(
                update(task_subscriptions).where(task_subscriptions.c.id == created.task_id)
                .values(status="failed", finished_at_ms=2)
            )

        lifecycle = service.attempt_broadcast
        assert isinstance(lifecycle, DownloadLifecycleService)
        lifecycle_backend = LifecycleBackend()
        lifecycle_backend.snapshots[live_gid] = observation(gid=live_gid, status="active")
        lifecycle.backend = lifecycle_backend

        started, release = _block_torrent_parse(monkeypatch)
        retry = asyncio.create_task(service.retry(user_id=user_id, task_id=created.task_id))
        await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=6)

        # 解析尚未返回：轮询与健康检查必须已经完成，而不是等 release。
        reconciled = await asyncio.wait_for(lifecycle.reconcile_live(), timeout=3)
        assert not release.is_set()
        assert lifecycle_backend.snapshot_calls == [live_gid]
        assert reconciled is not None

        app = create_app(
            settings=Settings(
                database_path=tmp_path / "probe.db",
                download_directory=tmp_path / "downloads",
                static_directory=tmp_path / "static",
                debug=True,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            response = await asyncio.wait_for(http.get("/api/health/live"), timeout=3)
        assert not release.is_set()
        assert response.status_code == 200
        assert response.json()["ok"] is True

        release.set()
        result = await asyncio.wait_for(retry, timeout=6)
        assert result.accepted is True
async def test_third_user_download_after_two_users_retire_every_reference(
    tmp_path: Path,
) -> None:
    """两用户先后删光同一内容的引用、物理删除未完成：第三人再下载落到新代际，配额只计第三人一份。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        identity = (await state.store.collect(state.attempt_id, (ManifestEntry("file.bin", 3),))).identity
        legacy = canonical_storage_path(identity.kind, identity.digest)
        files = manifest_files(("file.bin", 3))
        state.backend.snapshots[GID] = observation(status="complete", completed=3, files=files)
        await state.lifecycle.reconcile(state.backend.snapshots[GID])
        async with SQLiteUnitOfWork(state.database) as uow:
            accounts = AccountRepository(uow.connection)
            second = await accounts.create_user(
                username="second",
                password_hash="cd" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=100,
                now_ms=2,
            )
            third = await accounts.create_user(
                username="third",
                password_hash="ef" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=100,
                now_ms=3,
            )
            first_object = (
                await uow.connection.execute(
                    select(content_objects.c.id).where(content_objects.c.digest == identity.digest)
                )
            ).scalar_one()
            source_id = (
                await uow.connection.execute(
                    select(download_attempts.c.source_id).where(
                        download_attempts.c.id == state.attempt_id
                    )
                )
            ).scalar_one()
            first_file = (
                await uow.connection.execute(
                    select(user_files.c.id).where(user_files.c.user_id == state.user_id)
                )
            ).scalar_one()
            second_file = await ContentRepository(uow.connection).add_user_file(
                user_id=second, content_id=first_object, display_name="file.bin", now_ms=4
            )
            await QuotaRepository(uow.connection).rebuild(second)
        commands = LibraryCommandService(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            repository_factory=lambda uow: ContentRepository(uow.connection),
            quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
            clock_ms=lambda: 100,
            lease_owner="content-deletion",
            lease_ttl_ms=300_000,
        )

        await commands.delete_user_file(user_id=state.user_id, file_id=first_file)
        assert await content_rows_by_digest(state, identity.digest) == [
            (legacy, "active")
        ], "还有一位引用者：不认领物理删除"
        await commands.delete_user_file(user_id=second, file_id=second_file)
        assert await content_rows_by_digest(state, identity.digest) == [
            (legacy, "pending_delete")
        ]

        # 第三人再下载同一内容：旧对象已认领删除，新 attempt 入库只能落到自己的代际位。
        async with SQLiteUnitOfWork(state.database) as uow:
            downloads = DownloadRepository(uow.connection)
            retry_attempt = await downloads.create_attempt(
                source_id=source_id,
                resource_key="http:key",
                gid=PAYLOAD_GID,
                total_length=3,
                physical_reserved_bytes=3,
                now_ms=5,
            )
            await downloads.mark_submitted(retry_attempt)
            retry_task = await downloads.create_subscription(
                attempt_id=retry_attempt,
                user_id=third,
                reserved_bytes=3,
                display_name="file.bin",
                display_uri=None,
                now_ms=5,
            )
            await QuotaRepository(uow.connection).reserve(third, 3)
        retry_directory = state.root / str(retry_attempt)
        retry_directory.mkdir()
        (retry_directory / "file.bin").write_bytes(b"abc")
        state.backend.snapshots[PAYLOAD_GID] = observation(
            PAYLOAD_GID, status="complete", completed=3, files=files
        )
        await state.lifecycle.reconcile(state.backend.snapshots[PAYLOAD_GID])

        async with SQLiteUnitOfWork(state.database) as uow:
            downloads = DownloadRepository(uow.connection)
            retry_record = await downloads.get_attempt(retry_attempt)
            retry_subscription = await downloads.get_task(user_id=third, task_id=retry_task)
            quotas = QuotaRepository(uow.connection)
            first_quota = await quotas.get(state.user_id)
            second_quota = await quotas.get(second)
            third_quota = await quotas.get(third)
        generation = _generation_file(identity, retry_attempt)
        assert retry_record.status is AttemptStatus.COMPLETED
        assert retry_subscription.subscription_status is SubscriptionStatus.COMPLETED
        assert await content_rows_by_digest(state, identity.digest) == [
            (legacy, "pending_delete"),
            (generation, "active"),
        ]
        assert (first_quota.used_bytes, second_quota.used_bytes) == (0, 0)
        assert (third_quota.used_bytes, third_quota.reserved_bytes) == (3, 0), "配额只计第三人的引用"
        assert state.store.download_used_bytes() == 6, "旧代际未 finalize 前机器口径计两份"

        worker = ContentDeletionWorker(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            read_factory=lambda: SQLiteReadSession(state.database),
            repository_factory=lambda uow: ContentRepository(uow.connection),
            content_store=state.store,
            clock_ms=lambda: 100,
        )
        await worker.step_once()

        assert await content_rows_by_digest(state, identity.digest) == [(generation, "active")]
        assert state.store.download_used_bytes() == 3, "旧代际 finalize 后只剩新代际一份"

@pytest.mark.parametrize(
    "payload,preferences,expected_state,expected_calls,deliver_source",
    [
        (base64.b64encode(b"not a torrent").decode(), DownloadPreferences(), FollowState.NOT_TORRENT, 0, True),
        (make_torrent([("a.bin", 3)]), DownloadPreferences(auto_follow_bt=False), FollowState.DELIVER_ONLY, 0, True),
        (make_torrent([("a.bin", 3)]), DownloadPreferences(), FollowState.FOLLOWED, 1, False),
        (make_torrent([("a.bin", 3), ("b.bin", 5)]), DownloadPreferences(), FollowState.FOLLOWED, 1, False),
        (make_torrent([("a.bin", 3), ("b.bin", 5)]), DownloadPreferences(select_files_before_follow=True), FollowState.PENDING_SELECTION, 1, False),
        (make_torrent([("a.bin", 3)]), DownloadPreferences(keep_follow_source_torrent=True), FollowState.FOLLOWED, 1, True),
    ],
)
async def test_follow_plan_actions_and_source_delivery(
    tmp_path: Path,
    payload: str,
    preferences: DownloadPreferences,
    expected_state: FollowState,
    expected_calls: int,
    deliver_source: bool,
) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        await set_preferences(state, state.user_id, preferences)
        await complete_torrent_http(state, payload)
        record = await read_follow(state)
        assert record is not None
        assert record.state is expected_state
        assert record.source_delivered is deliver_source
        assert len(follow.commands.calls) == expected_calls
        assert (record.bt_task_id is not None) is (expected_calls == 1)
        async with SQLiteUnitOfWork(state.database) as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(state.attempt_id)
            contents = ContentRepository(uow.connection)
            file_id = await contents.find_user_file(
                user_id=state.user_id, content_id=attempt.completed_content_id
            )
            content = await contents.get_object(attempt.completed_content_id)
        assert (file_id is not None) is deliver_source
        assert content.deletion_state.value == ("active" if deliver_source else "pending_delete")


async def test_follow_plan_first_install_reads_bytes_after_install(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            assert (await uow.connection.execute(select(content_objects))).first() is None
        await complete_torrent_http(state, make_torrent([("a.bin", 3)]))
        assert len(follow.commands.calls) == 1
        record = await read_follow(state)
        assert record is not None and record.state is FollowState.FOLLOWED


async def test_follow_plan_domain_error_delivers_source(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        follow.commands.error = DomainError(ErrorCode.QUOTA_EXCEEDED, "配额不足")
        await complete_torrent_http(state, make_torrent())
        record = await read_follow(state)
        assert record is not None
        assert record.state is FollowState.FAILED
        assert record.error_code == ErrorCode.QUOTA_EXCEEDED.value
        assert record.source_delivered is True


async def test_follow_plan_rejected_submission_delivers_source(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        enable_follow(state)
        state.backend.reject_indexes = {0}
        await complete_torrent_http(state, make_torrent())
        record = await read_follow(state)
        assert record is not None
        assert record.state is FollowState.FAILED
        assert record.error_code == "aria2_1"
        assert record.source_delivered is True


async def test_follow_plan_reentry_reuses_bt_task(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        await complete_torrent_http(state, make_torrent())
        first = await read_follow(state)
        await follow.inner.plan(**follow.kwargs)
        second = await read_follow(state)
        assert len(follow.commands.calls) == 1
        assert first is not None and second is not None
        assert second.bt_task_id == first.bt_task_id


async def test_follow_plan_ignores_subscription_cancelled_during_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        original_install = state.store.install

        async def install_and_cancel(attempt_id: int, expected, manifest) -> None:
            await original_install(attempt_id, expected, manifest)
            async with SQLiteUnitOfWork(state.database) as uow:
                await DownloadRepository(uow.connection).cancel_subscription(
                    user_id=state.user_id, task_id=state.task_id, now_ms=100
                )

        monkeypatch.setattr(state.store, "install", install_and_cancel)
        await complete_torrent_http(state, make_torrent())
        assert follow.commands.calls == []
        assert await read_follow(state) is None


async def test_follow_plan_dual_source_pending_serial_reuses_task(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        await set_preferences(state, state.user_id, DownloadPreferences(select_files_before_follow=True))
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)])
        first_args = await prepare_http_attempt(state, payload, "first")
        second_args = await prepare_http_attempt(state, payload, "second")
        await follow.inner.plan(
            attempt=first_args[0],
            source=first_args[1],
            preparation=first_args[2],
            manifest=first_args[3],
        )
        await follow.inner.plan(
            attempt=second_args[0],
            source=second_args[1],
            preparation=second_args[2],
            manifest=second_args[3],
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            first = await repository.get_follow(source_attempt_id=first_args[0].id, user_id=state.user_id)
            second = await repository.get_follow(source_attempt_id=second_args[0].id, user_id=state.user_id)
        assert len(follow.commands.calls) == 1
        assert first is not None and second is not None
        assert first.bt_task_id == second.bt_task_id


async def test_follow_plan_dual_source_pending_interleaved_uses_duplicate(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        follow = enable_follow(state)
        await set_preferences(state, state.user_id, DownloadPreferences(select_files_before_follow=True))
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)])
        first_args = await prepare_http_attempt(state, payload, "first")
        second_args = await prepare_http_attempt(state, payload, "second")
        entered = 0
        both_entered = asyncio.Event()

        async def coordinate() -> None:
            nonlocal entered
            entered += 1
            if entered == 2:
                both_entered.set()
            await both_entered.wait()

        follow.commands.before_create = coordinate
        await asyncio.gather(
            follow.inner.plan(
                attempt=first_args[0],
                source=first_args[1],
                preparation=first_args[2],
                manifest=first_args[3],
            ),
            follow.inner.plan(
                attempt=second_args[0],
                source=second_args[1],
                preparation=second_args[2],
                manifest=second_args[3],
            ),
        )
        assert len(follow.commands.calls) == 2
        assert follow.commands.results[1].outcome.value == "duplicate"
        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            first = await repository.get_follow(source_attempt_id=first_args[0].id, user_id=state.user_id)
            second = await repository.get_follow(source_attempt_id=second_args[0].id, user_id=state.user_id)
        assert first is not None and second is not None
        assert first.bt_task_id == second.bt_task_id


async def test_follow_source_cleanup_default_marks_orphan_pending_delete(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        enable_follow(state)
        await complete_torrent_http(state, make_torrent())
        async with SQLiteUnitOfWork(state.database) as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(state.attempt_id)
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
        assert content.deletion_state.value == "pending_delete"


async def test_follow_source_cleanup_keep_preference_preserves_file(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        enable_follow(state)
        await set_preferences(
            state,
            state.user_id,
            DownloadPreferences(keep_follow_source_torrent=True),
        )
        await complete_torrent_http(state, make_torrent())
        async with SQLiteUnitOfWork(state.database) as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(state.attempt_id)
            contents = ContentRepository(uow.connection)
            content = await contents.get_object(attempt.completed_content_id)
            file_id = await contents.find_user_file(
                user_id=state.user_id, content_id=attempt.completed_content_id
            )
        assert content.deletion_state.value == "active"
        assert file_id is not None


async def test_follow_source_cleanup_one_retainer_preserves_shared_content(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        enable_follow(state)
        other_id = await add_subscriber(state)
        await set_preferences(
            state,
            other_id,
            DownloadPreferences(keep_follow_source_torrent=True),
        )
        await complete_torrent_http(state, make_torrent())
        async with SQLiteUnitOfWork(state.database) as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(state.attempt_id)
            contents = ContentRepository(uow.connection)
            content = await contents.get_object(attempt.completed_content_id)
            owner_file = await contents.find_user_file(
                user_id=state.user_id, content_id=attempt.completed_content_id
            )
            other_file = await contents.find_user_file(
                user_id=other_id, content_id=attempt.completed_content_id
            )
        assert content.deletion_state.value == "active"
        assert owner_file is None
        assert other_file is not None


@pytest.mark.parametrize(
    ("keep_source", "expected_name"),
    [(False, "bundle"), (True, "bundle (2)")],
)
async def test_follow_plan_keep_source_names_bt_task(
    tmp_path: Path, keep_source: bool, expected_name: str
) -> None:
    """保留源种子时源任务完成会建同名 user_file，源订阅名必须留在占用集让 BT 任务带序号；
    默认偏好下源文件不交付，源订阅名仍移出占用集。"""
    async with runtime(tmp_path, display_name="bundle") as state:
        follow = enable_follow(state)
        await set_preferences(
            state, state.user_id, DownloadPreferences(keep_follow_source_torrent=keep_source)
        )
        await complete_torrent_http(state, make_torrent([("a.bin", 3)], name="bundle"))
        record = await read_follow(state)
        assert record is not None and record.bt_task_id is not None
        assert follow.commands.calls[0]["exclude_task_id"] == (
            None if keep_source else state.task_id
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            task = await DownloadRepository(uow.connection).get_task(
                user_id=state.user_id, task_id=record.bt_task_id
            )
        assert task.name == expected_name


async def test_follow_plan_keep_source_both_tasks_complete_without_name_clash(
    tmp_path: Path,
) -> None:
    """保留源种子：源任务完成建 bundle 文件后 BT 任务再完成，不得撞 uq_user_files_user_name。"""
    async with runtime(tmp_path, display_name="bundle", quota=1000) as state:
        enable_follow(state)
        await set_preferences(
            state, state.user_id, DownloadPreferences(keep_follow_source_torrent=True)
        )
        await complete_torrent_http(state, make_torrent([("a.bin", 3)], name="bundle"))
        record = await read_follow(state)
        assert record is not None and record.bt_task_id is not None
        async with SQLiteUnitOfWork(state.database) as uow:
            bt_task = await DownloadRepository(uow.connection).get_task(
                user_id=state.user_id, task_id=record.bt_task_id
            )
        bt_directory = state.root / str(bt_task.attempt_id)
        bt_directory.mkdir()
        (bt_directory / "a.bin").write_bytes(b"abc")

        await state.lifecycle.reconcile(
            observation(
                gid=bt_task.gid,
                status="complete",
                total=3,
                completed=3,
                files=manifest_files(("a.bin", 3)),
            )
        )

        async with SQLiteUnitOfWork(state.database) as uow:
            repository = DownloadRepository(uow.connection)
            source_task = await repository.get_task(user_id=state.user_id, task_id=state.task_id)
            finished = await repository.get_task(user_id=state.user_id, task_id=record.bt_task_id)
            names = (
                await uow.connection.execute(
                    select(user_files.c.display_name).where(user_files.c.user_id == state.user_id)
                )
            ).scalars().all()
        assert source_task.subscription_status is SubscriptionStatus.COMPLETED
        assert finished.subscription_status is SubscriptionStatus.COMPLETED
        assert sorted(names) == ["bundle", "bundle (2)"]


async def test_selection_paused_never_auto_resumes(tmp_path: Path) -> None:
    async with runtime(tmp_path, kind="torrent", pause_code=SELECTION_PAUSED) as state:
        await state.lifecycle.reconcile(observation(status="paused"))
        attempt, _task, _quota = await read(state)
        assert attempt.status is AttemptStatus.PAUSED
        assert attempt.error_code == SELECTION_PAUSED
        assert state.backend.unpause_calls == []


async def test_selection_paused_subscription_stays_paused_and_hides_code(tmp_path: Path) -> None:
    async with runtime(tmp_path, kind="torrent", pause_code=SELECTION_PAUSED) as state:
        await state.lifecycle.reconcile(observation(status="paused"))
        _attempt, task, _quota = await read(state)
        projection = TaskProjector(
            observations=state.observations, clock_ms=lambda: 100
        ).project(task)
        assert projection.status is SubscriptionStatus.PAUSED
        assert projection.error_code is None


async def test_selection_paused_observation_keeps_aria2_file_indexes(tmp_path: Path) -> None:
    async with runtime(tmp_path, kind="torrent", pause_code=SELECTION_PAUSED) as state:
        await state.lifecycle.reconcile(
            observation(
                status="paused",
                files=manifest_files(("a.bin", 3), ("b.bin", 2)),
            )
        )
        _attempt, task, _quota = await read(state)
        projection = TaskProjector(
            observations=state.observations, clock_ms=lambda: 100
        ).project(task)
        assert [item.index for item in projection.files] == [1, 2]


async def seed_follow_for_task(state: Runtime, follow_state: FollowState) -> None:
    async with SQLiteUnitOfWork(state.database) as uow:
        await DownloadRepository(uow.connection).create_follow(
            source_attempt_id=state.attempt_id,
            user_id=state.user_id,
            state=follow_state,
            info_hash="ab" * 20,
            source_uri=None,
            file_count=1,
            bt_task_id=state.task_id,
            source_content_id=None,
            requires_selection=True,
            source_delivered=False,
            error_code=None,
            now_ms=1,
            expires_at_ms=1000,
        )


async def test_follow_task_failed_admission_failure_closes_pending_follow(
    tmp_path: Path,
) -> None:
    """待选择任务被外部工具放行后超出单任务上限：admit_size 自己写 FAILED，不经 _fail，
    收口挂在 _stop_failed。"""
    async with runtime(tmp_path, kind="torrent", pause_code=SELECTION_PAUSED) as state:
        enable_follow(state)
        await seed_follow_for_task(state, FollowState.PENDING_SELECTION)
        state.lifecycle.settings = lambda: SystemSettings(min_free_disk=0, max_task_size=1)

        await state.lifecycle.reconcile(observation(status="active", total=3))

        record = await read_follow(state)
        assert record is not None
        assert record.state is FollowState.FAILED
        assert record.bt_task_id == state.task_id
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert state.backend.stop_calls == [GID]


@pytest.mark.parametrize(
    "follow_state", [FollowState.FOLLOWED, FollowState.APPLYING_SELECTION]
)
async def test_follow_task_failed_leaves_other_open_states_untouched(
    tmp_path: Path, follow_state: FollowState
) -> None:
    """失败只收口 pending_selection：followed 由取消收口，applying_selection 由 _recover_follow 收口。"""
    async with runtime(tmp_path, kind="torrent", pause_code=SELECTION_PAUSED) as state:
        enable_follow(state)
        await seed_follow_for_task(state, follow_state)

        await state.lifecycle.reconcile(observation(status="error"))

        record = await read_follow(state)
        assert record is not None
        assert record.state is follow_state
        attempt, _task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED


async def test_follow_task_failed_http_source_skips_follow_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 任务失败可能带几十个订阅：不为它们逐个查 follow。"""
    async with runtime(tmp_path) as state:
        enable_follow(state)

        def unexpected(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("HTTP 任务失败不应查询 follow")

        monkeypatch.setattr(DownloadRepository, "list_follows_for_task", unexpected)
        await state.lifecycle.reconcile(observation(status="error"))

        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert task.subscription_status is SubscriptionStatus.FAILED


async def test_unknown_length_active_polls_keep_progress_without_degraded(tmp_path: Path) -> None:
    async with runtime(tmp_path, total=None) as state:
        state.backend.snapshots[GID] = observation(status="active", total=None, completed=2)
        await state.lifecycle.reconcile(state.backend.snapshots[GID])
        state.backend.snapshots[GID] = observation(status="active", total=None, completed=4)
        await state.lifecycle.reconcile(state.backend.snapshots[GID])
        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.ACTIVE
        assert attempt.total_length is None
        assert attempt.completed_length == 4
        assert task.completed_bytes == 4
        assert quota.reserved_bytes == 4
        assert state.connectivity.status(is_admin=True).status == "ok"


async def test_unknown_length_paused_resume_keeps_null_and_visible_progress(tmp_path: Path) -> None:
    async with runtime(tmp_path, total=None) as state:
        state.backend.snapshots[GID] = observation(status="paused", total=None, completed=2)
        original_unpause = state.backend.unpause

        async def unpause_unknown(*, gid: str) -> None:
            await original_unpause(gid=gid)
            state.backend.snapshots[gid] = observation(
                gid, status="active", total=None, completed=2,
                files=manifest_files(("file.bin", 2)),
            )

        state.backend.unpause = unpause_unknown
        await state.lifecycle.reconcile(state.backend.snapshots[GID])
        attempt, task, _quota = await read(state)
        projection = TaskProjector(
            observations=state.observations, clock_ms=lambda: 100
        ).project(task)
        assert attempt.error_code is None
        assert attempt.total_length is None
        assert task.completed_bytes == 2
        assert projection.completed_bytes == 2
        assert [item.index for item in projection.files] == [1]


async def test_unknown_length_zero_byte_file_completes_with_zero_usage(tmp_path: Path) -> None:
    async with runtime(tmp_path, total=None) as state:
        put_download(state, b"")
        await state.lifecycle.reconcile(
            observation(
                status="complete", total=None, completed=0,
                files=manifest_files(("file.bin", 0)),
            )
        )
        attempt, task, quota = await read(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            content = await ContentRepository(uow.connection).get_object(
                attempt.completed_content_id
            )
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert content.size == 0
        assert quota.used_bytes == 0


async def test_unknown_length_known_total_completed_over_total_still_fails(tmp_path: Path) -> None:
    async with runtime(tmp_path, total=3) as state:
        with pytest.raises(DomainError) as caught:
            await state.lifecycle.reconcile(
                observation(status="active", total=3, completed=4)
            )
        assert caught.value.code is ErrorCode.INVALID_STATE


async def test_external_pause_consecutive_observations_keep_reason(tmp_path: Path) -> None:
    async with runtime(tmp_path, pause_code=None) as state:
        await state.lifecycle.reconcile(observation(status="paused"))
        await state.lifecycle.reconcile(observation(status="paused"))
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.PAUSED
        assert attempt.error_code == EXTERNAL_PAUSED
        assert task.subscription_status is SubscriptionStatus.PAUSED
        assert state.backend.unpause_calls == []


async def test_external_pause_steady_state_skips_admission_and_preserves_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path, pause_code=None) as state:
        directory = put_download(state, b"a")
        paused = observation(status="paused", total=3, completed=1)
        await state.lifecycle.reconcile(paused)
        monkeypatch.setattr(state.store, "machine_free_bytes", lambda: 1)

        await state.lifecycle.reconcile(paused)

        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.PAUSED
        assert attempt.error_code == EXTERNAL_PAUSED
        assert task.subscription_status is SubscriptionStatus.PAUSED
        assert state.backend.stop_calls == []
        assert directory.is_dir()
        assert (directory / "file.bin").read_bytes() == b"a"


async def test_external_pause_resume_active_still_checks_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path, pause_code=None) as state:
        directory = put_download(state, b"a")
        await state.lifecycle.reconcile(observation(status="paused", total=3, completed=1))
        monkeypatch.setattr(state.store, "machine_free_bytes", lambda: 1)

        await state.lifecycle.reconcile(observation(status="active", total=3, completed=1))

        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == ErrorCode.PHYSICAL_SPACE_EXCEEDED.value
        assert task.subscription_status is SubscriptionStatus.FAILED
        assert task.error_code == ErrorCode.PHYSICAL_SPACE_EXCEEDED.value
        assert state.backend.stop_calls == [GID]
        assert not directory.exists()


async def test_external_pause_waiting_resume_clears_reason(tmp_path: Path) -> None:
    async with runtime(tmp_path, pause_code=None) as state:
        await state.lifecycle.reconcile(observation(status="paused"))
        await state.lifecycle.reconcile(observation(status="waiting"))
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.WAITING
        assert attempt.error_code is None
        assert task.subscription_status is SubscriptionStatus.WAITING
        assert state.backend.unpause_calls == []


async def test_admission_failure_keeps_pause_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        async def fail_admit(attempt, snapshot) -> DomainError:
            return DomainError(ErrorCode.QUOTA_EXCEEDED, "配额不足")

        monkeypatch.setattr(state.lifecycle, "_admit", fail_admit)
        await state.lifecycle.reconcile(observation(status="active"))
        attempt, task, _quota = await read(state)
        assert attempt.error_code == ADMISSION_PAUSED
        assert state.backend.unpause_calls == []
        assert state.backend.stop_calls == [GID]
        assert task.subscription_status is SubscriptionStatus.QUEUED


async def test_f01_ingestion_errors_do_not_degrade_connectivity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        async def failing_install(*args: object, **kwargs: object) -> None:
            raise OSError("模拟入库失败")

        monkeypatch.setattr(state.store, "install", failing_install)
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        with pytest.raises(OSError):
            await state.lifecycle.reconcile(state.backend.snapshots[GID])
        assert state.connectivity.status(is_admin=True).status == "ok"
        assert await state.lifecycle.recover_ingestions() is False
        assert state.connectivity.status(is_admin=True).status == "ok"
        await state.lifecycle._on_gid(GID)
        assert state.connectivity.status(is_admin=True).status == "ok"


async def test_f01_snapshot_rpc_failures_degrade_after_two_rounds(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        assert await state.lifecycle.reconcile_live() is False
        assert state.connectivity.status(is_admin=True).status == "ok"
        assert await state.lifecycle.reconcile_live() is False
        assert state.connectivity.status(is_admin=True).status == "degraded"


async def test_f01_snapshot_failure_counts_once_per_round(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        calls: list[int] = []
        original = state.connectivity.record_failure

        def record_failure() -> None:
            calls.append(1)
            original()

        state.connectivity.record_failure = record_failure
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        assert await state.lifecycle.reconcile_live() is False
        assert len(calls) == 1


async def test_f01_missing_gid_snapshot_is_reachable(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        assert await state.lifecycle.reconcile_live() is False
        assert state.connectivity.status(is_admin=True).status == "ok"


async def test_f01_slow_probe_failure_still_degrades(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).fail_attempt(
                state.attempt_id, error_code="aria2_error", now_ms=2
            )
        state.backend.version_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        now = 100
        rounds = 0
        state.lifecycle.clock_ms = lambda: now

        async def stop(delay: float) -> None:
            nonlocal now, rounds
            rounds += 1
            now += 60_001
            if rounds == 2:
                raise asyncio.CancelledError

        state.lifecycle.sleep = stop
        with pytest.raises(asyncio.CancelledError):
            await state.lifecycle.run_polling()
        assert state.connectivity.status(is_admin=True).status == "degraded"


async def test_f01_on_gid_snapshot_failure_degrades(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        state.backend.snapshot_errors[GID] = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        await state.lifecycle._on_gid(GID)
        await state.lifecycle._on_gid(GID)
        assert state.connectivity.status(is_admin=True).status == "degraded"
