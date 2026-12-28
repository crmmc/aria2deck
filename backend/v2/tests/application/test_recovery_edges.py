from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from aria2deck.application.downloads.broadcast import TaskBroadcast
from aria2deck.application.downloads.models import (
    AttemptRecord,
    BackendSubmissionResult,
    ManifestEntry,
    SourceRecord,
    Submission,
    TaskProjection,
    UriDownloadInput,
)
from aria2deck.application.downloads.preflight import (
    HttpPreflight,
    PreflightHttpClient,
    PreflightLimits,
)
from aria2deck.application.downloads.recovery import DownloadRecoveryService, RecoveryReport
from aria2deck.domain.downloads import AttemptStatus, FollowState, SubscriptionStatus
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import parse_torrent
from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient, _RpcRejected
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.schema import (
    content_objects,
    download_attempts,
    task_subscriptions,
    torrent_follows,
    user_files,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.application.test_download_command_edges import (
    HangingPreflightClient,
    pending_selection,
)
from tests.application.test_download_command_edges import (
    runtime as command_runtime,
)
from tests.application.test_download_lifecycle import (
    GID,
    Runtime,
    enable_follow,
    make_lifecycle,
    manifest_files,
    observation,
    put_download,
    read,
    runtime,
)
from tests.download_fakes import (
    FakePreflightClient,
    FakeSubmissionBackend,
    FakeTrackers,
    make_torrent,
)


def submission(gid: str = "0000000000000001") -> Submission:
    return Submission(
        1,
        gid,
        SourceRecord(1, "magnet", "magnet:key", {"uri": "magnet:?xt=urn:btih:" + "ab" * 20}, {}, None, "file", None, None),
    )


def legacy_http_submission(
    gid: str = "000000000000000a", *, preflighted: bool = False
) -> Submission:
    """升级前登记的 HTTP 来源：原始地址、镜像在键里，payload 无预检标记。"""
    payload: dict[str, object] = {
        "uris": ["https://origin.example/file.bin", "https://mirror.example/file.bin"]
    }
    if preflighted:
        payload["preflighted"] = True
    return Submission(
        2,
        gid,
        SourceRecord(2, "http", "http:legacy", payload, {"headers": {"x-auth": "secret"}}, None, "file.bin", None, None),
    )


def follow_recovery(commands, backend, clock_ms: Callable[[], int]) -> DownloadRecoveryService:
    return DownloadRecoveryService(
        uow_factory=commands.uow_factory,
        read_factory=commands.uow_factory,
        repository_factory=commands.repository_factory,
        backend=backend,
        trackers=commands.trackers,
        clock_ms=clock_ms,
        lifecycle=None,
        follow=commands.attempt_broadcast.follow,
        settings=commands.settings,
        preflight=commands.preflight,
    )


class Repository:
    def __init__(
        self,
        submissions: list[Submission],
        stops: list[str] | None = None,
        submitted_http: list[Submission] | None = None,
    ) -> None:
        self.submissions = submissions
        self.stops = stops or []
        self.submitted_http = submitted_http or []
        self.submitted: list[int] = []
        self.uncertain: list[int] = []
        self.failed: list[int] = []
        self.failure_codes: list[str] = []
        self.failure_gids: list[str | None] = []
        self.confirmed_stops: list[str] = []
        self.rewritten: list[tuple[int, str]] = []
        self.planned: list[int] = []
        self.attempts = {
            item.attempt_id: AttemptRecord(
                id=item.attempt_id,
                source_id=item.source.id,
                resource_key=item.source.resource_key,
                gid=item.gid,
                status=AttemptStatus.QUEUED,
                completed_content_id=None,
                submission_state="uncertain",
                total_length=None,
                completed_length=0,
                physical_reserved_bytes=0,
                created_at_ms=item.created_at_ms,
            )
            for item in [*submissions, *self.submitted_http]
        }

    async def list_recovery_submissions(self) -> list[Submission]:
        return list(self.submissions)

    async def list_submitted_http(self) -> list[Submission]:
        return list(self.submitted_http)

    async def rewrite_http_payload(self, source_id: int, payload_json: str) -> None:
        self.rewritten.append((source_id, payload_json))

    async def mark_planned(self, attempt_id: int) -> None:
        self.planned.append(attempt_id)
        self.attempts[attempt_id] = replace(
            self.attempts[attempt_id], submission_state="planned"
        )
        candidate = next(item for item in self.submitted_http if item.attempt_id == attempt_id)
        self.submissions.append(candidate)

    async def list_uncertain_stops(self) -> list[str]:
        return list(self.stops)

    async def get_preflight_user_id(self, attempt_id: int) -> int | None:
        return 7

    async def mark_submitted(self, attempt_id: int) -> None:
        self.submitted.append(attempt_id)

    async def mark_uncertain(self, attempt_id: int) -> None:
        self.uncertain.append(attempt_id)

    async def get_attempt(self, attempt_id: int) -> AttemptRecord:
        return self.attempts[attempt_id]

    async def fail_attempt(
        self,
        attempt_id: int,
        *,
        error_code: str,
        now_ms: int,
        expected_gid: str | None = None,
    ) -> None:
        self.failed.append(attempt_id)
        self.failure_codes.append(error_code)
        self.failure_gids.append(expected_gid)

    async def confirm_stopped_gid(self, gid: str) -> None:
        self.confirmed_stops.append(gid)

    async def list_quota_user_ids(self) -> list[int]:
        return [7]


def service(
    repository: Repository,
    backend: FakeSubmissionBackend,
    *,
    lifecycle: RecordingLifecycle | None = None,
    quota: RecordingQuota | None = None,
    preflight: PreflightHttpClient | None = None,
    preflight_limits: PreflightLimits | None = None,
) -> DownloadRecoveryService:
    return DownloadRecoveryService(
        uow_factory=lambda: UoW(),
        read_factory=lambda: UoW(),
        repository_factory=lambda _uow: repository,
        backend=backend,
        trackers=FakeTrackers(("udp://tracker.example:80",)),
        clock_ms=lambda: 100,
        lifecycle=lifecycle,
        settings=SystemSettings,
        preflight=HttpPreflight(client=preflight or FakePreflightClient(), limits=preflight_limits),
        quota_repository_factory=(lambda _uow: quota) if quota is not None else None,
    )


class UoW:
    @property
    def connection(self) -> object:
        return object()

    async def __aenter__(self) -> UoW:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


def use_terminal_confirmation(
    backend: FakeSubmissionBackend,
    monkeypatch: pytest.MonkeyPatch,
    *,
    download_directory: Path,
    status: str,
    settings: Callable[[], SystemSettings] = SystemSettings,
) -> Aria2SubmissionClient:
    """恢复与首提共用真实 confirm，只把 tellStatus 的 aria2 响应替换成指定终态。"""
    client = Aria2SubmissionClient(settings=settings, download_directory=download_directory)

    async def fake_call(
        _settings: SystemSettings, method: str, params: list[object], **_kwargs: object
    ) -> object:
        assert method == "aria2.tellStatus"
        return {"gid": params[0], "status": status}

    monkeypatch.setattr(client, "_call", fake_call)
    monkeypatch.setattr(backend, "confirm", client.confirm)
    return client


def integrated_recovery(
    state: Runtime, preflight: FakePreflightClient
) -> DownloadRecoveryService:
    return DownloadRecoveryService(
        uow_factory=lambda: SQLiteUnitOfWork(state.database),
        read_factory=lambda: SQLiteReadSession(state.database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        backend=state.backend,
        trackers=FakeTrackers(),
        clock_ms=lambda: 100,
        lifecycle=state.lifecycle,
        settings=lambda: SystemSettings(min_free_disk=0),
        preflight=HttpPreflight(client=preflight),
    )


async def seed_uncertain(state: Runtime) -> None:
    """runtime 默认 submitted；直接构造首提从 planned 转为 uncertain 后的恢复现场。"""
    async with SQLiteUnitOfWork(state.database) as uow:
        await uow.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == state.attempt_id)
            .values(submission_state="uncertain")
        )


async def test_follow_recover_applying_selection_replays_options(tmp_path: Path) -> None:
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, follow, _attempt, _payload = await pending_selection(commands, user_id, backend)
        backend.change_option_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        backend.change_option_error = None
        backend.selection_operations.clear()

        await follow_recovery(commands, backend, lambda: 100).recover()

        assert backend.selection_operations == ["change_option", "unpause"]
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.FOLLOWED


@pytest.mark.parametrize("status", ["active", "waiting", "complete"])
async def test_follow_recover_treats_resumed_task_as_followed_without_unpause(
    tmp_path: Path, status: str
) -> None:
    """unpause 已到达 aria2 但置 followed 前中断：aria2 对非 paused 任务拒绝 unpause（code=1），
    恢复必须先看状态，已恢复的直接收口，不重做两步 RPC。"""
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(commands, user_id, backend)
        backend.unpause_error_after_call = DomainError(ErrorCode.RPC_UNAVAILABLE, "crash")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        backend.unpause_error_after_call = None
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.APPLYING_SELECTION
        backend.selection_operations.clear()
        backend.snapshots[attempt.gid] = replace(backend.snapshots[attempt.gid], status=status)

        await follow.recover_incomplete()

        assert backend.selection_operations == []
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.FOLLOWED


async def test_follow_recover_isolates_rpc_failure_and_converges_next_round(
    tmp_path: Path,
) -> None:
    """一条 follow 的 RPC 失败只影响它自己：其他候选照常收口，recover 不抛，下一轮重试收敛。"""
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        async with commands.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        first, follow, first_attempt, _payload = await pending_selection(commands, user_id, backend)
        backend.unpause_error_after_call = DomainError(ErrorCode.RPC_UNAVAILABLE, "crash")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=user_id, task_id=first.task_id, selected_file_indexes=[1]
            )
        backend.unpause_error_after_call = None
        second, _follow, _attempt, _payload = await pending_selection(commands, other_id, backend)
        backend.change_option_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=other_id, task_id=second.task_id, selected_file_indexes=[2]
            )
        backend.snapshots[first_attempt.gid] = replace(
            backend.snapshots[first_attempt.gid], status="active"
        )
        backend.selection_operations.clear()

        await follow.recover_incomplete()

        assert backend.selection_operations == ["change_option"], "第一条跳过，第二条改选项失败"
        async with commands.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            first_record = await repository.get_follow_for_task(first.task_id)
            second_record = await repository.get_follow_for_task(second.task_id)
        assert first_record.state is FollowState.FOLLOWED
        assert second_record.state is FollowState.APPLYING_SELECTION

        backend.change_option_error = None
        await follow.recover_incomplete()

        assert backend.selection_operations == ["change_option", "change_option", "unpause"]
        async with commands.uow_factory() as uow:
            second_record = await DownloadRepository(uow.connection).get_follow_for_task(
                second.task_id
            )
        assert second_record.state is FollowState.FOLLOWED


@pytest.mark.parametrize(
    ("attempt_status", "expected_state", "expected_error"),
    [
        ("completed", FollowState.FOLLOWED, None),
        ("failed", FollowState.FAILED, "follow_apply_failed"),
        ("cancelled", FollowState.FAILED, "follow_apply_failed"),
    ],
)
async def test_follow_recover_closes_follow_when_task_already_terminal(
    tmp_path: Path, attempt_status: str, expected_state: FollowState, expected_error: str | None
) -> None:
    """unpause 之后任务已跑完或被判定终态：follow 分别收口为 followed / failed，不再调 RPC。"""
    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.schema import download_attempts

    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(commands, user_id, backend)
        backend.unpause_error_after_call = DomainError(ErrorCode.RPC_UNAVAILABLE, "crash")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        async with commands.uow_factory() as uow:
            await uow.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == attempt.id)
                .values(status=attempt_status)
            )
        backend.selection_operations.clear()

        await follow.recover_incomplete()

        assert backend.selection_operations == []
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is expected_state
        assert record.error_code == expected_error


@pytest.mark.parametrize("snapshot_status", [None, "error", "removed"])
async def test_follow_recover_leaves_follow_open_when_task_unreadable_or_broken(
    tmp_path: Path, snapshot_status: str | None
) -> None:
    """GID 缺失或 aria2 报 error/removed：不动 follow 行、不调 RPC，等 lifecycle 判定终态后收口。"""
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(commands, user_id, backend)
        backend.change_option_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError):
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        backend.change_option_error = None
        if snapshot_status is None:
            del backend.snapshots[attempt.gid]
        else:
            backend.snapshots[attempt.gid] = replace(
                backend.snapshots[attempt.gid], status=snapshot_status
            )
        backend.selection_operations.clear()

        await follow.recover_incomplete()

        assert backend.selection_operations == []
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.APPLYING_SELECTION


async def test_follow_recover_creating_with_terminal_source_marks_failed(
    tmp_path: Path,
) -> None:
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        from aria2deck.application.downloads.models import UriDownloadInput

        source = await commands.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("https://example.com/source")],
        )
        async with commands.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            await repository.create_follow(
                source_attempt_id=source[0].attempt_id,
                user_id=user_id,
                state=FollowState.CREATING,
                info_hash="ab" * 20,
                source_uri=None,
                file_count=1,
                source_content_id=None,
                requires_selection=False,
                source_delivered=False,
                error_code=None,
                now_ms=1,
            )
            await repository.fail_attempt(
                source[0].attempt_id, error_code="aria2_error", now_ms=2
            )

        await follow_recovery(commands, backend, lambda: 100).recover()

        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow(
                source_attempt_id=source[0].attempt_id, user_id=user_id
            )
        assert record.state is FollowState.FAILED


async def test_follow_recover_creating_without_source_marks_failed(tmp_path: Path) -> None:
    """上传种子的 follow 没有源 attempt：CREATING 只可能是建 BT 任务途中中断，恢复时直接收口为失败。"""
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        async with commands.uow_factory() as uow:
            await DownloadRepository(uow.connection).create_follow(
                source_attempt_id=None,
                user_id=user_id,
                state=FollowState.CREATING,
                info_hash="ab" * 20,
                source_uri=None,
                file_count=1,
                source_content_id=None,
                requires_selection=False,
                source_delivered=False,
                error_code=None,
                now_ms=1,
            )

        await follow_recovery(commands, backend, lambda: 100).recover()

        async with commands.uow_factory() as uow:
            rows = (
                await uow.connection.execute(
                    select(torrent_follows).where(torrent_follows.c.source_attempt_id.is_(None))
                )
            ).all()
        assert len(rows) == 1
        assert rows[0].state == FollowState.FAILED
        assert rows[0].error_code == "follow_create_failed"
        assert bool(rows[0].source_delivered) is True


async def test_follow_recover_expired_pending_cancels_and_stops(tmp_path: Path) -> None:
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, _follow, attempt, _payload = await pending_selection(commands, user_id, backend)

        await follow_recovery(commands, backend, lambda: 2000).recover()

        assert backend.stop_calls == [attempt.gid]
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.EXPIRED


@pytest.mark.parametrize("terminal", ["failed", "cancelled", "completed", "not_found"])
async def test_follow_expire_pending_marks_terminal_attempt_expired(
    tmp_path: Path, terminal: str
) -> None:
    """到期 follow 的 BT 任务已终态或订阅行已不在该用户名下：直接标 expired，不发 stop。

    终态订阅取消会抛 INVALID_STATE，修复前 expire_pending 每轮白开一次写事务再回滚。
    bt_task_id 外键是 SET NULL，真实删订阅行会先清掉 bt_task_id，所以 not_found 用
    把 follow 挂到另一个用户名下来构造同一种 get_task NOT_FOUND。
    """
    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
    from aria2deck.infrastructure.sqlite.schema import download_attempts, torrent_follows

    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, _follow, attempt, _payload = await pending_selection(commands, user_id, backend)
        async with commands.uow_factory() as uow:
            if terminal == "not_found":
                other_id = await AccountRepository(uow.connection).create_user(
                    username="other", password_hash="cd" * 32, is_admin=False,
                    is_initial_password=False, quota_bytes=None, now_ms=1,
                )
                await uow.connection.execute(
                    update(torrent_follows)
                    .where(torrent_follows.c.bt_task_id == pending.task_id)
                    .values(user_id=other_id)
                )
            else:
                await uow.connection.execute(
                    update(download_attempts)
                    .where(download_attempts.c.id == attempt.id)
                    .values(status=terminal)
                )

        await follow_recovery(commands, backend, lambda: 2000).recover()

        assert backend.stop_calls == []
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.EXPIRED


async def test_follow_recover_unexpired_pending_is_untouched(tmp_path: Path) -> None:
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        pending, _follow, _attempt, _payload = await pending_selection(commands, user_id, backend)

        await follow_recovery(commands, backend, lambda: 100).recover()

        assert backend.stop_calls == []
        async with commands.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.PENDING_SELECTION


async def test_empty_recovery_is_a_noop() -> None:
    backend = FakeSubmissionBackend()
    result = await service(Repository([]), backend).recover()
    assert result == RecoveryReport()
    assert backend.submit_calls == []


async def test_existing_gid_is_confirmed_without_resubmission() -> None:
    repository = Repository([submission()])
    backend = FakeSubmissionBackend()
    result = await service(repository, backend).recover()
    assert result.recovered == 1
    assert repository.submitted == [1]
    assert backend.submit_calls == []


@pytest.mark.parametrize("failure", ["count", "gid", "confirm", "transport"])
async def test_unconfirmed_recovery_keeps_candidate_uncertain(failure: str) -> None:
    repository = Repository([submission()])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    if failure == "count":
        backend.replies = []
    elif failure == "gid":
        backend.replies = [BackendSubmissionResult(True, gid="wrong")]
    elif failure == "transport":
        backend.confirm_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")
    result = await service(repository, backend).recover()
    assert result.uncertain == 1
    assert repository.uncertain == [1]
    assert repository.submitted == []


async def test_definite_recovery_rejection_is_failed_not_retried() -> None:
    repository = Repository([submission()])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    backend.reject_indexes = {0}
    result = await service(repository, backend).recover()
    assert result.failed == 1
    assert repository.failed == [1]
    assert repository.failure_gids == ["0000000000000001"]
    assert repository.uncertain == []


async def test_recovery_stop_success_and_failure_are_counted() -> None:
    backend = FakeSubmissionBackend()
    repository = Repository([], ["abc"])
    result = await service(repository, backend).recover()
    assert result.stopped == 1
    assert repository.confirmed_stops == ["abc"]

    backend = FakeSubmissionBackend()
    backend.stop_error = DomainError(ErrorCode.INVALID_STATE, "offline")
    result = await service(Repository([], ["abc"]), backend).recover()
    assert result.uncertain == 1


async def test_stop_confirmation_failure_isolated_and_worker_can_run_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeSubmissionBackend()
    repository = Repository([], ["first", "bad", "last"])

    async def confirm_with_one_failure(gid: str) -> None:
        if gid == "bad":
            raise DomainError(ErrorCode.RPC_UNAVAILABLE, "数据库暂不可用")
        repository.confirmed_stops.append(gid)
        repository.stops.remove(gid)

    monkeypatch.setattr(repository, "confirm_stopped_gid", confirm_with_one_failure)
    recovery = service(repository, backend)

    first = await recovery.recover_pending()
    second = await recovery.recover_pending()

    assert (first.stopped, first.uncertain) == (2, 1)
    assert (second.stopped, second.uncertain) == (0, 1)
    assert repository.confirmed_stops == ["first", "last"]
    assert backend.stop_calls.count("bad") == 2


async def test_recovery_stops_run_outside_submission_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeSubmissionBackend()
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_stop(*, gid: str) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(backend, "stop", blocking_stop)
    repository = Repository([], ["abc"])
    recovery = service(repository, backend)
    recovering = asyncio.create_task(recovery.recover_pending())
    await started.wait()
    try:
        # stops 的网络停止期间锁必须空闲：create / retry 的提交路径不能被阻塞。
        await asyncio.wait_for(recovery.submission_lock.acquire(), timeout=1)
        recovery.submission_lock.release()
    finally:
        release.set()
        report = await recovering
    assert report.stopped == 1
    assert repository.confirmed_stops == ["abc"]


async def test_candidates_are_frozen_before_external_side_effects() -> None:
    first = submission()
    repository = Repository([first])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    backend.mark_confirmed_on_submit = True
    original = backend.submit_many

    async def submit_and_add(submissions: list[Submission], *, trackers: tuple[str, ...]) -> list[BackendSubmissionResult]:
        repository.submissions.append(submission("0000000000000002"))
        return await original(submissions, trackers=trackers)

    backend.submit_many = submit_and_add
    result = await service(repository, backend).recover()
    assert result.recovered == 1
    assert len(backend.submit_calls) == 1


class RecordingLifecycle:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.ingestion_ok = True
        self.reconcile_ok = True
        self.cleanup_ok = True
        self.purge_error = False

    async def broadcast_attempt(self, attempt_id: int) -> None:
        self.events.append(f"broadcast:{attempt_id}")

    async def recover_ingestions(self) -> bool:
        self.events.append("ingestions")
        return self.ingestion_ok

    async def reconcile_live(self) -> bool:
        self.events.append("live")
        return self.reconcile_ok

    async def cleanup_terminal(self) -> bool:
        self.events.append("cleanup")
        return self.cleanup_ok

    async def purge_orphans(self) -> None:
        self.events.append("orphans")
        if self.purge_error:
            raise DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")


class RecordingQuota:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def rebuild(self, user_id: int) -> None:
        self.events.append(f"quota:{user_id}")


async def test_full_recovery_orders_repair_accounting_cleanup_before_orphans() -> None:
    events: list[str] = []
    lifecycle = RecordingLifecycle(events)
    quota = RecordingQuota(events)
    result = await service(Repository([]), FakeSubmissionBackend(), lifecycle=lifecycle, quota=quota).recover()
    assert result == RecoveryReport()
    assert events == ["ingestions", "live", "quota:7", "cleanup", "orphans"]


@pytest.mark.parametrize("failure", ["ingestion", "live", "cleanup", "stop"])
async def test_unconfirmed_recovery_never_purges_orphans(failure: str) -> None:
    events: list[str] = []
    lifecycle = RecordingLifecycle(events)
    backend = FakeSubmissionBackend()
    repository = Repository([], ["abc"] if failure == "stop" else [])
    if failure == "ingestion":
        lifecycle.ingestion_ok = False
    elif failure == "live":
        lifecycle.reconcile_ok = False
    elif failure == "cleanup":
        lifecycle.cleanup_ok = False
    else:
        backend.stop_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
    await service(repository, backend, lifecycle=lifecycle).recover()
    assert "orphans" not in events


async def test_orphan_enumeration_failure_is_non_destructive_and_does_not_abort_startup() -> None:
    events: list[str] = []
    lifecycle = RecordingLifecycle(events)
    lifecycle.purge_error = True
    result = await service(Repository([]), FakeSubmissionBackend(), lifecycle=lifecycle).recover()
    assert result == RecoveryReport()
    assert events[-1] == "orphans"


def test_orphan_cleanup_exception_has_explicit_non_blocking_reason() -> None:
    source = Path(
        "src/aria2deck/application/downloads/recovery.py"
    ).read_text(encoding="utf-8")

    assert "孤儿枚举或清理失败时放弃本轮，不得阻断启动" in source


async def test_submission_timeout_keeps_stop_uncertain_and_broadcasts_failure() -> None:
    repository = Repository([replace(submission(), created_at_ms=100)])
    backend = FakeSubmissionBackend()
    backend.confirm_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")
    events: list[str] = []
    recovery = service(repository, backend, lifecycle=RecordingLifecycle(events))
    recovery.clock_ms = lambda: 60_100

    result = await recovery.recover_pending()

    assert result.failed == 1
    assert result.uncertain == 1
    assert repository.failed == [1]
    assert repository.failure_codes == ["submission_timeout"]
    assert repository.failure_gids == ["0000000000000001"]
    assert repository.uncertain == [1]
    assert events == ["broadcast:1"]


async def test_submission_retries_do_not_refresh_total_age() -> None:
    repository = Repository([replace(submission(), created_at_ms=100)])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    now = [50_100]
    recovery = service(repository, backend)
    recovery.clock_ms = lambda: now[0]

    first = await recovery.recover_pending()
    assert first.uncertain == 1
    assert repository.failed == []

    now[0] = 60_100
    second = await recovery.recover_pending()
    assert second.failed == 1
    assert repository.failure_codes == ["submission_timeout"]
    assert len(backend.submit_calls) == 2


async def test_expired_submission_still_recovers_when_confirmation_succeeds() -> None:
    repository = Repository([replace(submission(), created_at_ms=100)])
    recovery = service(repository, FakeSubmissionBackend())
    recovery.clock_ms = lambda: 60_100

    result = await recovery.recover_pending()

    assert result.recovered == 1
    assert result.failed == 0
    assert repository.submitted == [1]


async def test_recovery_terminal_first_confirmation_complete_marks_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次 confirm 看到 complete 也应直接落 submitted，而不是把整批转成 uncertain。"""
    async def offline_rpc(*args: object, **kwargs: object) -> object:
        raise _RpcRejected(-32603)

    # 应用 lifespan 的连通性探测也走 RPC 替身，测试进程不访问真实 aria2。
    monkeypatch.setattr(Aria2SubmissionClient, "_call", offline_rpc)
    async with command_runtime(tmp_path) as (commands, user_id, _principal, backend):
        use_terminal_confirmation(
            backend,
            monkeypatch,
            download_directory=tmp_path / "downloads",
            status="complete",
            settings=commands.settings,
        )

        created = await commands.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("https://example.com/small-file")],
        )

        assert created[0].accepted is True
        attempt_id = created[0].attempt_id
        assert attempt_id is not None
        async with commands.uow_factory() as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(attempt_id)
        assert attempt.submission_state == "submitted"
        assert len(backend.submit_calls) == 1


async def test_recovery_terminal_complete_http_preserves_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次确认漏掉完成通知后，恢复应入库既有字节，不得重提失败后清理文件。"""
    async with runtime(tmp_path) as state:
        put_download(state)
        await seed_uncertain(state)
        use_terminal_confirmation(
            state.backend, monkeypatch, download_directory=state.root, status="complete"
        )
        state.backend.snapshots[GID] = observation(
            status="complete", completed=3, files=manifest_files(("file.bin", 3))
        )
        state.backend.reject_indexes = {0}
        preflight = FakePreflightClient()

        report = await integrated_recovery(state, preflight).recover()

        assert report == RecoveryReport(recovered=1)
        assert state.backend.submit_calls == []
        assert preflight.calls == []
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert attempt.completed_content_id is not None
        async with SQLiteUnitOfWork(state.database) as uow:
            content = (
                await uow.connection.execute(
                    select(content_objects).where(
                        content_objects.c.id == attempt.completed_content_id
                    )
                )
            ).one()
        assert (state.root / content.storage_path).read_bytes() == b"abc"


async def test_recovery_terminal_error_uses_native_lifecycle_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        await seed_uncertain(state)
        use_terminal_confirmation(
            state.backend, monkeypatch, download_directory=state.root, status="error"
        )
        state.backend.snapshots[GID] = observation(status="error", error_code="7")
        state.backend.reject_indexes = {0}
        preflight = FakePreflightClient()

        report = await integrated_recovery(state, preflight).recover()

        assert report == RecoveryReport(recovered=1)
        assert state.backend.submit_calls == []
        assert preflight.calls == []
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.FAILED
        assert attempt.error_code == "aria2_native_7"
        assert task.error_code == "aria2_native_7"


async def test_recovery_terminal_complete_magnet_preserves_metadata_and_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path, kind="magnet", total=None, pause_code=None) as state:
        enable_follow(state)
        payload = make_torrent([("file.bin", 3)], name="bundle")
        content = base64.b64decode(payload)
        info_hash = parse_torrent(payload).info_hash
        directory = state.root / str(state.attempt_id)
        directory.mkdir()
        (directory / f"{info_hash}.torrent").write_bytes(content)
        await seed_uncertain(state)
        client = use_terminal_confirmation(
            state.backend, monkeypatch, download_directory=state.root, status="complete"
        )
        state.backend.snapshots[GID] = client._parse_snapshot(
            {
                "gid": GID,
                "status": "complete",
                "infoHash": info_hash,
                "totalLength": str(len(content)),
                "completedLength": str(len(content)),
                "files": [
                    {
                        "path": f"[METADATA]{info_hash}",
                        "length": str(len(content)),
                        "completedLength": str(len(content)),
                        "index": "1",
                        "selected": "true",
                    }
                ],
            },
            GID,
            state.attempt_id,
        )
        original_submit = state.backend.submit_many

        async def reject_source_resubmission(
            submissions: list[Submission], *, trackers: tuple[str, ...]
        ) -> list[BackendSubmissionResult]:
            state.backend.reject_indexes = (
                {0}
                if any(item.attempt_id == state.attempt_id for item in submissions)
                else set()
            )
            return await original_submit(submissions, trackers=trackers)

        monkeypatch.setattr(state.backend, "submit_many", reject_source_resubmission)

        report = await integrated_recovery(state, FakePreflightClient()).recover()

        assert report == RecoveryReport(recovered=1)
        submitted_attempts = [
            item.attempt_id
            for call in state.backend.submit_calls
            for item in call
        ]
        assert state.attempt_id not in submitted_attempts
        attempt, task, _quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert attempt.completed_content_id is not None
        async with SQLiteUnitOfWork(state.database) as uow:
            content_row = (
                await uow.connection.execute(
                    select(content_objects).where(
                        content_objects.c.id == attempt.completed_content_id
                    )
                )
            ).one()
            follow = (
                await uow.connection.execute(
                    select(torrent_follows).where(
                        torrent_follows.c.source_attempt_id == state.attempt_id
                    )
                )
            ).one()
        assert (state.root / content_row.storage_path).read_bytes() == content
        assert follow.state == FollowState.FOLLOWED.value
        assert follow.bt_task_id is not None
        assert follow.error_code is None


async def test_pending_worker_never_runs_full_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    recovery = service(
        Repository([]),
        FakeSubmissionBackend(),
        lifecycle=RecordingLifecycle(events),
        quota=RecordingQuota(events),
    )

    async def pending() -> RecoveryReport:
        events.append("pending")
        return RecoveryReport()

    async def full() -> RecoveryReport:
        events.append("full")
        return RecoveryReport()

    async def stop(delay: float) -> None:
        assert delay == 2.0
        raise asyncio.CancelledError

    monkeypatch.setattr(recovery, "recover_pending", pending, raising=False)
    monkeypatch.setattr(recovery, "recover", full)
    monkeypatch.setattr(recovery, "sleep", stop, raising=False)
    with pytest.raises(asyncio.CancelledError):
        await recovery.run_worker()
    assert events == ["pending"]


@pytest.mark.parametrize("failure", ["rejection", "timeout"])
@pytest.mark.parametrize(
    "stale",
    ["cancelled", "handoff", "failed", "completed", "content_intent", "ingestion_intent"],
)
async def test_submission_failure_ignores_stale_or_ingesting_attempt(
    failure: str, stale: str
) -> None:
    candidate = replace(submission(), created_at_ms=100)
    repository = Repository([candidate])
    current = repository.attempts[candidate.attempt_id]
    if stale == "cancelled":
        current = replace(current, status=AttemptStatus.CANCELLED)
    elif stale == "handoff":
        current = replace(current, gid="0000000000000002")
    elif stale == "failed":
        current = replace(current, status=AttemptStatus.FAILED)
    elif stale == "completed":
        current = replace(current, status=AttemptStatus.COMPLETED)
    elif stale == "content_intent":
        current = replace(current, completed_content_id=9)
    else:
        current = replace(current, ingestion_started_at_ms=100)
    repository.attempts[candidate.attempt_id] = current
    backend = FakeSubmissionBackend()
    events: list[str] = []
    recovery = service(repository, backend, lifecycle=RecordingLifecycle(events))
    if failure == "rejection":
        backend.confirm_default = False
        backend.reject_indexes = {0}
    else:
        backend.confirm_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")
        recovery.clock_ms = lambda: 60_100

    result = await recovery.recover_pending()

    assert result.recovered == 0
    assert result.failed == 0
    assert repository.failed == []
    assert events == []


async def test_submission_timeout_defers_to_persisted_ingestion_and_settles_once(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        put_download(state)
        async with SQLiteUnitOfWork(state.database) as uow:
            downloads = DownloadRepository(uow.connection)
            await downloads.mark_uncertain(state.attempt_id)
            await downloads.start_ingestion(
                state.attempt_id, expected_gid="0123456789abcdef", now_ms=50
            )
            # 完成意图与清单同一事务落库：恢复路径按清单入库，不再扫磁盘。
            await downloads.record_manifest(
                state.attempt_id, entries=(ManifestEntry("file.bin", 3),), now_ms=50
            )
        state.backend.confirm_error = DomainError(
            ErrorCode.SUBMISSION_UNCERTAIN, "offline"
        )
        recovery = DownloadRecoveryService(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            read_factory=lambda: SQLiteReadSession(state.database),
            repository_factory=lambda uow: DownloadRepository(uow.connection),
            backend=state.backend,
            trackers=FakeTrackers(),
            clock_ms=lambda: 60_100,
            lifecycle=state.lifecycle,
            settings=SystemSettings,
            preflight=HttpPreflight(client=FakePreflightClient()),
        )

        report = await recovery.recover_pending()

        assert report.failed == 0
        attempt, _, quota = await read(state)
        assert attempt.status is AttemptStatus.QUEUED
        assert attempt.ingestion_started_at_ms == 50
        assert quota.reserved_bytes == 3

        assert await state.lifecycle.recover_ingestions() is True
        assert await state.lifecycle.recover_ingestions() is True
        await state.lifecycle.reconcile(
            observation(
                status="complete", completed=3, files=manifest_files(("file.bin", 3))
            )
        )

        attempt, task, quota = await read(state)
        assert attempt.status is AttemptStatus.COMPLETED
        assert task.subscription_status is SubscriptionStatus.COMPLETED
        assert quota.used_bytes == 3
        assert quota.reserved_bytes == 0
        async with SQLiteUnitOfWork(state.database) as uow:
            assert len((await uow.connection.execute(select(content_objects))).all()) == 1
            assert len((await uow.connection.execute(select(user_files))).all()) == 1


class _FailedProjection:
    """恢复入口用例的终态投影：只验证锁与单帧，不重复真实投影断言。"""

    async def get_task(self, *, user_id: int, task_id: int) -> TaskProjection:
        return TaskProjection(
            id=task_id,
            status=SubscriptionStatus.FAILED,
            status_label="失败",
            name="file.bin",
            display_uri=None,
            total_bytes=3,
            completed_bytes=0,
            download_speed=0,
            upload_speed=0,
            peer_count=0,
            connection_count=0,
            files=(),
            observation_fresh=False,
            reserved_bytes=0,
            error_code="failed_elsewhere",
            retryable=True,
            created_at_ms=1,
            updated_at_ms=1,
            finished_at_ms=1,
        )


async def test_broadcast_entry_waits_for_the_attempt_lock_and_publishes_once(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as state:
        bus = TaskBroadcast()
        sink = bus.subscribe(state.user_id)
        async with SQLiteUnitOfWork(state.database) as uow:
            await DownloadRepository(uow.connection).fail_attempt(
                state.attempt_id, error_code="failed_elsewhere", now_ms=100
            )
        lifecycle = make_lifecycle(state)
        lifecycle.broadcast = bus
        lifecycle.queries = _FailedProjection()
        lock = lifecycle._locks.setdefault(state.attempt_id, asyncio.Lock())
        await lock.acquire()
        started = asyncio.Event()

        async def call() -> None:
            started.set()
            await lifecycle.broadcast_attempt(state.attempt_id)

        task = asyncio.create_task(call())
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0.05)
        assert not task.done(), "公开广播入口必须先取得 attempt 锁"
        lock.release()
        await asyncio.wait_for(task, timeout=2)

        frames = []
        while sink.queue:
            frames.append(sink.queue.popleft())
        assert [(message.task_id, message.status) for message in frames] == [
            (state.task_id, "failed")
        ]

        await lifecycle.broadcast_attempt(state.attempt_id)
        assert list(sink.queue) == [], "去重窗口内再次广播不重复推送"


# --- A3：升级前登记的 HTTP 来源在恢复路径预检后直连 ---

ORIGIN = "https://origin.example/file.bin"
MIRROR = "https://mirror.example/file.bin"


async def test_planned_preflight_rewrites_payload_then_submits_final_url() -> None:
    """aria2 无该 gid 的旧候选：先预检改写载荷，再按预检后的最终地址提交，写入键不变。"""
    candidate = legacy_http_submission()
    repository = Repository([candidate])
    # 候选是 planned 任务，从未提交到 aria2：confirm 为 false 触发预检，提交后 confirm 为 true 完成状态机。
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    backend.mark_confirmed_on_submit = True
    preflight = FakePreflightClient()
    preflight.final_urls = {ORIGIN: "https://cdn.example/file.bin?v=2"}
    preflight.sizes = {ORIGIN: 4096}

    result = await service(repository, backend, preflight=preflight).recover_pending()

    assert result.recovered == 1
    assert [url for url, _ in preflight.calls] == [ORIGIN, MIRROR]
    assert preflight.calls[0][1] == {"x-auth": "secret"}
    assert len(repository.rewritten) == 1
    payload = json.loads(repository.rewritten[0][1])
    assert payload == {
        "uris": ["https://cdn.example/file.bin?v=2", MIRROR],
        "original_uris": [ORIGIN, MIRROR],
        "preflighted": True,
        "declared_size": 4096,
    }
    submitted = backend.submit_calls[0][0]
    assert submitted.attempt_id == candidate.attempt_id
    assert submitted.source.resource_key == "http:legacy"
    assert submitted.source.payload["uris"][0] == "https://cdn.example/file.bin?v=2"
    assert repository.submitted == [2]


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址"), "permission_denied"),
        (DomainError(ErrorCode.UPSTREAM_FAILURE, "上游预检超时"), "upstream_failure"),
    ],
)
async def test_planned_preflight_failure_fails_attempt_without_submission(
    error: DomainError, expected_code: str
) -> None:
    """预检风控拒绝与超时都让 attempt 失败，不提交 aria2，也不改写载荷。"""
    repository = Repository([legacy_http_submission()])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    preflight = FakePreflightClient()
    preflight.errors = {ORIGIN: error}

    result = await service(repository, backend, preflight=preflight).recover_pending()

    assert result.failed == 1
    assert repository.failure_codes == [expected_code]
    assert repository.failure_gids == ["000000000000000a"]
    assert repository.uncertain == []
    assert backend.submit_calls == []
    assert repository.rewritten == []


async def test_recovery_preflight_user_timeout_keeps_submission_uncertain() -> None:
    repository = Repository([legacy_http_submission()])
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    recovery = service(
        repository,
        backend,
        preflight=HangingPreflightClient(),
        preflight_limits=PreflightLimits(total_timeout_seconds=0.01),
    )

    result = await recovery.recover_pending()

    assert result.uncertain == 1
    assert result.failed == 0
    assert repository.uncertain == [2]
    assert repository.failed == []
    assert backend.submit_calls == []


@pytest.mark.parametrize(
    ("age_ms", "expected_failure_codes"),
    [
        # 提交年龄在 60 秒提交预算内：预检排队超时只进入 uncertain，保留重试语义。
        (100, []),
        (59_999, []),
        # 达到或超过 60 秒提交预算：uncertain 后按 submission_timeout 结算失败。
        (60_000, ["submission_timeout"]),
        (60_001, ["submission_timeout"]),
    ],
)
async def test_recovery_preflight_user_timeout_settles_by_submission_age(
    age_ms: int, expected_failure_codes: list[str]
) -> None:
    """预检排队超时按提交年龄分流：预算内可重试，达到预算结算失败。"""
    now_ms = 100_000
    repository = Repository(
        [replace(legacy_http_submission(), created_at_ms=now_ms - age_ms)]
    )
    backend = FakeSubmissionBackend()
    backend.confirm_default = False
    recovery = service(
        repository,
        backend,
        preflight=HangingPreflightClient(),
        preflight_limits=PreflightLimits(total_timeout_seconds=0.01),
    )
    recovery.clock_ms = lambda: now_ms

    result = await recovery.recover_pending()

    assert result.uncertain == 1
    assert result.failed == len(expected_failure_codes)
    assert repository.uncertain == [2]
    assert repository.failed == ([2] if expected_failure_codes else [])
    assert repository.failure_codes == expected_failure_codes
    assert repository.failure_gids == (["000000000000000a"] if expected_failure_codes else [])
    assert backend.submit_calls == []


@pytest.mark.parametrize("reverse_insertion", [False, True])
async def test_recovery_preflight_user_is_minimum_active_subscriber(
    tmp_path: Path, reverse_insertion: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            accounts = AccountRepository(uow.connection)
            first_id = await accounts.create_user(
                username="first",
                password_hash="cd" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
            second_id = await accounts.create_user(
                username="second",
                password_hash="ef" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
            downloads = DownloadRepository(uow.connection)
            subscriber_ids = [second_id, first_id] if reverse_insertion else [first_id, second_id]
            for index, subscriber_id in enumerate(subscriber_ids):
                await downloads.create_subscription(
                    attempt_id=state.attempt_id,
                    user_id=subscriber_id,
                    reserved_bytes=0,
                    display_name=f"shared-{index}.bin",
                    display_uri=None,
                    now_ms=1,
                )
            await uow.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == state.task_id)
                .values(status="cancelled")
            )

        preflight = HttpPreflight(client=FakePreflightClient())
        recording = AsyncMock(wraps=preflight.payload)
        monkeypatch.setattr(preflight, "payload", recording)
        recovery = DownloadRecoveryService(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            read_factory=lambda: SQLiteUnitOfWork(state.database),
            repository_factory=lambda uow: DownloadRepository(uow.connection),
            backend=state.backend,
            trackers=FakeTrackers(()),
            clock_ms=lambda: 100,
            settings=SystemSettings,
            preflight=preflight,
        )
        async with SQLiteUnitOfWork(state.database) as uow:
            candidate = await DownloadRepository(uow.connection).get_submission(state.attempt_id)

        first = await recovery._preflight_legacy_http(candidate)
        second = await recovery._preflight_legacy_http(candidate)

        assert first[1] is None
        assert second[1] is None
        assert [call.kwargs["user_id"] for call in recording.await_args_list] == [
            first_id,
            first_id,
        ]


async def test_recovery_preflight_user_without_active_subscriber_uses_system_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as state:
        async with SQLiteUnitOfWork(state.database) as uow:
            await uow.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == state.task_id)
                .values(status="cancelled")
            )
            candidate = await DownloadRepository(uow.connection).get_submission(state.attempt_id)
        preflight = HttpPreflight(client=FakePreflightClient())
        recording = AsyncMock(wraps=preflight.payload)
        monkeypatch.setattr(preflight, "payload", recording)
        recovery = DownloadRecoveryService(
            uow_factory=lambda: SQLiteUnitOfWork(state.database),
            read_factory=lambda: SQLiteUnitOfWork(state.database),
            repository_factory=lambda uow: DownloadRepository(uow.connection),
            backend=state.backend,
            trackers=FakeTrackers(()),
            clock_ms=lambda: 100,
            settings=SystemSettings,
            preflight=preflight,
        )

        _candidate, failure = await recovery._preflight_legacy_http(candidate)

        assert failure is None
        assert [call.kwargs["user_id"] for call in recording.await_args_list] == [0]


async def test_planned_preflight_is_skipped_when_gid_already_in_aria2() -> None:
    """aria2 已有同 gid 时不预检：对已在下载的任务预检会白白消耗一次上游请求。"""
    repository = Repository([legacy_http_submission()])
    backend = FakeSubmissionBackend()
    preflight = FakePreflightClient()

    result = await service(repository, backend, preflight=preflight).recover_pending()

    assert result.recovered == 1
    assert preflight.calls == []
    assert repository.rewritten == []
    assert backend.submit_calls == []
    assert repository.submitted == [2]


async def test_submitted_requeue_stops_then_preflights_and_resubmits_same_gid() -> None:
    """升级前已提交到 aria2 的 HTTP 任务：stop → planned → 预检改写 → 同 gid 重提续传。

    aria2 客户端把 missing_gid 也归为停止成功（既有 test_stop_treats_missing_gid_as_stopped），
    恢复层看到的是同一条路径。
    """
    candidate = legacy_http_submission("000000000000000b")
    repository = Repository([], submitted_http=[candidate])
    # 不设 confirm_default=False：第一次 confirm 为 false 来自 stop 把 gid 标为已移除，重提后回到在途。
    backend = FakeSubmissionBackend()
    backend.mark_confirmed_on_submit = True
    preflight = FakePreflightClient()
    preflight.final_urls = {ORIGIN: "https://cdn.example/file.bin"}

    result = await service(repository, backend, preflight=preflight).recover()

    assert backend.stop_calls == ["000000000000000b"]
    assert repository.planned == [2]
    assert json.loads(repository.rewritten[0][1])["preflighted"] is True
    assert [item.gid for item in backend.submit_calls[0]] == ["000000000000000b"]
    assert backend.submit_calls[0][0].source.payload["uris"][0] == "https://cdn.example/file.bin"
    assert result.recovered == 1


async def test_submitted_requeue_keeps_attempt_submitted_when_stop_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """aria2 不可达时保持 submitted，不中断启动，用户手动重试会走预检路径。"""
    repository = Repository([], submitted_http=[legacy_http_submission("000000000000000c")])
    backend = FakeSubmissionBackend()
    backend.stop_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "aria2 暂时不可用")
    preflight = FakePreflightClient()

    with caplog.at_level("WARNING", logger="aria2deck.application.downloads.recovery"):
        result = await service(repository, backend, preflight=preflight).recover()

    assert result == RecoveryReport()
    assert repository.planned == []
    assert repository.rewritten == []
    assert backend.submit_calls == []
    assert preflight.calls == []
    assert "升级前 HTTP 任务停止失败" in caplog.text


async def test_submitted_requeue_skips_already_preflighted_http() -> None:
    repository = Repository(
        [], submitted_http=[legacy_http_submission("000000000000000d", preflighted=True)]
    )
    backend = FakeSubmissionBackend()

    await service(repository, backend).recover()

    assert backend.stop_calls == []
    assert repository.planned == []
    assert repository.submissions == []
