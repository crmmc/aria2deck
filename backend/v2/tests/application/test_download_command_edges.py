from __future__ import annotations

import asyncio
import base64
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

import aria2deck.application.downloads.torrent_parsing as torrent_parsing
from aria2deck.application.accounts.models import Principal
from aria2deck.application.downloads.commands import (
    DownloadCommandService,
    _from_source,
    plan_uri_download,
    prepare_torrent_download,
    prepare_uri_download,
)
from aria2deck.application.downloads.models import (
    BackendSubmissionResult,
    ContentPreparation,
    DownloadObservation,
    DownloadWriteResult,
    ManifestEntry,
    ObservedFile,
    RegistrationResult,
    SourceRecord,
    UriDownloadInput,
)
from aria2deck.application.downloads.preflight import (
    HttpPreflight,
    PreflightLimits,
    PreflightOutcome,
    payload_json,
)
from aria2deck.application.downloads.recovery import DownloadRecoveryService
from aria2deck.bootstrap import create_app
from aria2deck.domain.accounts import CredentialKind
from aria2deck.domain.content import ContentIdentity, ContentKind
from aria2deck.domain.downloads import (
    SELECTION_PAUSED,
    AttemptStatus,
    DownloadPreferences,
    FollowState,
    RegistrationOutcome,
    legacy_http_resource_key,
)
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import TorrentMetadata, parse_torrent
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from tests.download_fakes import (
    FakePreflightClient,
    FakeSubmissionBackend,
    install_offline_preflight,
    make_torrent,
)


class SelectionBackend(FakeSubmissionBackend):
    def __init__(self) -> None:
        super().__init__()
        self.snapshots: dict[str, DownloadObservation] = {}
        self.change_option_calls: list[tuple[str, dict[str, str]]] = []
        self.unpause_calls: list[str] = []
        self.selection_operations: list[str] = []
        self.change_option_error: DomainError | None = None
        self.unpause_error_after_call: DomainError | None = None

    async def snapshot(self, *, gid: str, attempt_id: int) -> DownloadObservation | None:
        return self.snapshots.get(gid)

    async def change_option(self, *, gid: str, options: dict[str, str]) -> None:
        self.change_option_calls.append((gid, options))
        self.selection_operations.append("change_option")
        if self.change_option_error is not None:
            raise self.change_option_error

    async def unpause(self, *, gid: str) -> None:
        self.unpause_calls.append(gid)
        self.selection_operations.append("unpause")
        # 调用已到达 aria2 并生效，但应用侧在置 followed 之前中断。
        if self.unpause_error_after_call is not None:
            raise self.unpause_error_after_call

    async def remove_result(self, *, gid: str) -> None:
        self.snapshots.pop(gid, None)


class FixedMachineSpace:
    def __init__(self, free_bytes: int) -> None:
        self.free_bytes = free_bytes

    def machine_free_bytes(self) -> int:
        return self.free_bytes


@asynccontextmanager
async def runtime(tmp_path: Path) -> AsyncIterator[tuple[DownloadCommandService, int, Principal, FakeSubmissionBackend]]:
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "v2.db",
            download_directory=tmp_path / "downloads",
            static_directory=tmp_path / "static",
            debug=True,
        )
    )
    async with app.router.lifespan_context(app):
        await app.state.supervisor.stop()
        view = await app.state.account_service.create_user(
            None,
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=None,
        )
        principal = Principal(view.user, CredentialKind.SESSION, "session")
        backend = SelectionBackend()
        app.state.download_commands.backend = backend
        app.state.download_lifecycle.backend = backend
        app.state.download_follow.backend = backend
        install_offline_preflight(app.state.download_commands.preflight)
        yield app.state.download_commands, view.user.id, principal, backend


@asynccontextmanager
async def recovery_runtime(
    tmp_path: Path,
) -> AsyncIterator[tuple[DownloadCommandService, DownloadRecoveryService, int]]:
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "v2.db",
            download_directory=tmp_path / "downloads",
            static_directory=tmp_path / "static",
            debug=True,
        )
    )
    async with app.router.lifespan_context(app):
        await app.state.supervisor.stop()
        view = await app.state.account_service.create_user(
            None,
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=None,
        )
        install_offline_preflight(app.state.download_commands.preflight)
        yield app.state.download_commands, app.state.download_recovery, view.user.id


async def seed_recovery_candidate(
    commands: DownloadCommandService, *, user_id: int, submission_state: str
) -> RegistrationResult:
    registered = await commands._register(
        user_id=user_id,
        prepared=await prepare_uri_download(
            plan_uri_download("https://example.com/cancel-race", {}),
            user_id=user_id,
            preflight=commands.preflight,
            max_bytes=commands.settings().max_task_size,
        ),
    )
    if submission_state == "uncertain":
        async with commands.uow_factory() as uow:
            await DownloadRepository(uow.connection).mark_uncertain(registered.attempt_id)
    return registered


async def pending_selection(
    service: DownloadCommandService, user_id: int, backend: SelectionBackend
):
    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

    payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
    source = await service.create_uris(
        user_id=user_id,
        items=[UriDownloadInput("https://example.com/source")],
    )
    pending = await service.create_torrent(
        user_id=user_id,
        payload_base64=payload,
        selected_file_indexes=None,
        pause_for_selection=True,
    )
    assert pending.task_id is not None and pending.attempt_id is not None
    metadata = parse_torrent(payload)
    async with service.uow_factory() as uow:
        repository = DownloadRepository(uow.connection)
        attempt = await repository.get_attempt(pending.attempt_id)
        await repository.create_follow(
            source_attempt_id=source[0].attempt_id,
            user_id=user_id,
            state=FollowState.PENDING_SELECTION,
            info_hash=metadata.info_hash,
            source_uri="https://example.com/source",
            file_count=2,
            bt_task_id=pending.task_id,
            source_content_id=None,
            requires_selection=True,
            source_delivered=False,
            error_code=None,
            now_ms=1,
            expires_at_ms=1000,
        )
        await uow.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt.id)
            .values(status=AttemptStatus.PAUSED)
        )
        await uow.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.id == pending.task_id)
            .values(status="paused")
        )
    backend.snapshots[attempt.gid] = DownloadObservation(
        gid=attempt.gid,
        observed_at_ms=1,
        status="paused",
        download_speed=0,
        upload_speed=0,
        peer_count=0,
        connection_count=0,
        total_length=8,
        files=(
            ObservedFile("a.bin", 3, 0, True, "bundle/a.bin", 1),
            ObservedFile("b.bin", 5, 0, True, "bundle/b.bin", 2),
        ),
    )
    follow = service.attempt_broadcast.follow
    assert follow is not None
    return pending, follow, attempt, payload


async def complete_selected_target(
    service: DownloadCommandService, user_id: int, target, *, owned: bool
) -> int:
    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
    from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
    from aria2deck.infrastructure.sqlite.schema import task_subscriptions

    async with service.uow_factory() as uow:
        repository = DownloadRepository(uow.connection)
        contents = ContentRepository(uow.connection)
        quota = QuotaRepository(uow.connection)
        content_id = await contents.create_object(
            kind="file",
            digest="ef" * 32,
            size=3,
            storage_path="objects/selected-target",
            now_ms=2,
        )
        await repository.complete_attempt(target.attempt_id, content_id=content_id, now_ms=2)
        await quota.release(user_id, 3)
        await uow.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.id == target.task_id)
            .values(reserved_bytes=0)
        )
        if owned:
            await contents.add_user_file(
                user_id=user_id,
                content_id=content_id,
                display_name="bundle",
                now_ms=2,
            )
            await quota.complete_download(
                user_id, 0, content_size=3, already_owned=False
            )
    return content_id


class CoordinatedSubmissionBackend(FakeSubmissionBackend):
    def __init__(self) -> None:
        super().__init__()
        self.confirm_default = False
        self.mark_confirmed_on_submit = True
        self.confirm_started = asyncio.Event()
        self.release_confirm = asyncio.Event()
        self.confirm_entries = 0
        self.operations: list[str] = []

    async def confirm(self, *, gid: str) -> bool:
        self.confirm_entries += 1
        if self.confirm_entries == 1:
            self.confirm_started.set()
            await self.release_confirm.wait()
        return await super().confirm(gid=gid)

    async def submit_many(self, submissions, *, trackers):
        self.operations.extend(f"submit:{item.gid}" for item in submissions)
        return await super().submit_many(submissions, trackers=trackers)

    async def stop(self, *, gid: str) -> None:
        self.operations.append(f"stop:{gid}")
        await super().stop(gid=gid)


async def test_create_batch_validates_size_and_all_business_failures_skip_network(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        for items in ([], [UriDownloadInput("https://example.com")] * 31):
            with pytest.raises(DomainError) as caught:
                await service.create_uris(user_id=user_id, items=items)
            assert caught.value.code is ErrorCode.INVALID_INPUT
        results = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("ftp://example.com/file")]
        )
        assert results[0].accepted is False
        assert backend.submit_calls == []
        with pytest.raises(DomainError):
            await service.cancel(user_id=user_id, task_ids=[])


async def _create_batch_charges_once_for_duplicate_and_reports_rate_limit(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.domain.settings import replace

        current = service.rate_limiter.settings()
        limited = replace(current, create_task_rate_limit=1)
        service.rate_limiter.settings = lambda: limited
        results = await service.create_uris(
            user_id=user_id,
            items=[
                UriDownloadInput("https://example.com/a"),
                UriDownloadInput(" https://example.com/a "),
                UriDownloadInput("https://example.com/b"),
            ],
        )
        assert [result.accepted for result in results] == [True, True, False]
        assert results[1].outcome is RegistrationOutcome.DUPLICATE
        assert results[2].error_code == ErrorCode.RATE_LIMITED
        assert len(backend.submit_calls) == 1


@pytest.mark.parametrize("shape", ["count", "gid", "confirm"])
async def _submission_shape_and_confirmation_failures_are_uncertain(
    tmp_path: Path, shape: str
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        if shape == "count":
            backend.replies = []
        elif shape == "gid":
            backend.replies = [BackendSubmissionResult(True, gid="wrong")]
        else:
            backend.confirm_default = False
        with pytest.raises(DomainError) as caught:
            await service.create_uris(
                user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
            )
        assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN


async def _non_uncertain_tracker_failure_is_not_mislabeled(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        class BrokenTrackers:
            async def current(self) -> tuple[str, ...]:
                raise DomainError(ErrorCode.INVALID_STATE, "bad cache")

        service.trackers = BrokenTrackers()
        with pytest.raises(DomainError) as caught:
            await service.create_uris(
                user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
            )
        assert caught.value.code is ErrorCode.INVALID_STATE


async def _torrent_duplicate_shared_join_cancel_and_retry_create_new_attempt(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other",
                password_hash="cd" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
        payload = make_torrent([("a", 3), ("b", 5)])
        first = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[2]
        )
        duplicate = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[2]
        )
        joined = await service.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=[2]
        )
        assert first.outcome is RegistrationOutcome.CREATED
        assert duplicate.outcome is RegistrationOutcome.DUPLICATE
        assert joined.outcome is RegistrationOutcome.JOINED_LIVE
        assert joined.task_id != first.task_id
        assert len(backend.submit_calls) == 1

        await service.cancel(user_id=other_id, task_ids=[joined.task_id])
        assert backend.stop_calls == []
        rejoined = await service.retry(user_id=other_id, task_id=joined.task_id)
        assert rejoined.outcome is RegistrationOutcome.JOINED_LIVE
        await service.cancel(user_id=user_id, task_ids=[first.task_id])
        assert backend.stop_calls == []
        await service.cancel(user_id=other_id, task_ids=[rejoined.task_id])
        assert len(backend.stop_calls) == 1
        repeated = await service.cancel(user_id=other_id, task_ids=[rejoined.task_id])
        assert repeated[0].accepted is False
        retried = await service.retry(user_id=other_id, task_id=rejoined.task_id)
        assert retried.outcome is RegistrationOutcome.CREATED
        assert retried.attempt_id != first.attempt_id

        # An already submitted attempt is not submitted again by the confirmation pass.
        await service._submit({retried.attempt_id: DownloadWriteResult(True, attempt_id=retried.attempt_id)})


async def test_cancel_stop_failure_fans_out_the_cancelled_frame_through_the_public_entry(
    tmp_path: Path,
) -> None:
    """停止失败仍经公开带锁入口扇出库里的取消终态，总线上的帧与取消的任务对应。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        lifecycle = service.attempt_broadcast
        sink = lifecycle.broadcast.subscribe(user_id)
        created = (
            await service.create_uris(
                user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
            )
        )[0]
        backend.stop_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")

        results = await service.cancel(user_id=user_id, task_ids=[created.task_id])

        assert results[0].accepted is True and results[0].stop_confirmed is False
        assert backend.stop_calls
        assert [(message.task_id, message.status) for message in sink.queue] == [
            (created.task_id, "cancelled")
        ]


async def test_source_retry_rejects_detached_or_corrupt_payloads() -> None:
    base = SourceRecord(
        id=1,
        kind="http",
        resource_key="http:key",
        payload={"uris": []},
        options={},
        selected_file_indexes=None,
        display_name="file",
        display_uri=None,
        detached_at_ms=1,
    )
    with pytest.raises(DomainError):
        await _from_source(base)
    from dataclasses import replace

    with pytest.raises(DomainError):
        await _from_source(replace(base, detached_at_ms=None, kind="torrent", payload={}))
    with pytest.raises(DomainError):
        await _from_source(replace(base, detached_at_ms=None, payload={}))
    with pytest.raises(DomainError):
        await _from_source(replace(base, detached_at_ms=None, kind="unknown"))


async def test_definite_rejection_uses_stable_fallback_code(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        backend.replies = [BackendSubmissionResult(False)]
        results = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
        )
        assert results[0].accepted is False
        assert results[0].error_code == "aria2_rejected"


async def test_rejection_does_not_stop_confirmation_of_later_batch_items(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        backend.reject_indexes = {0}
        results = await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("https://example.com/a"), UriDownloadInput("https://example.com/b")],
        )
        assert [result.accepted for result in results] == [False, True]
        assert len(backend.confirm_calls) == 1


@pytest.mark.parametrize("mode", ["false", "raise"])
async def test_confirmation_failure_keeps_confirmed_items_submitted(
    tmp_path: Path, mode: str
) -> None:
    class SecondConfirmFailsBackend(FakeSubmissionBackend):
        async def submit_many(self, submissions, *, trackers):
            self.confirm_results[submissions[1].gid] = False
            return await super().submit_many(submissions, trackers=trackers)

        async def confirm(self, *, gid: str) -> bool:
            if mode == "raise" and len(self.confirm_calls) == 1:
                self.confirm_calls.append(gid)
                raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "下载提交后无法确认")
            return await super().confirm(gid=gid)

    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        backend = SecondConfirmFailsBackend()
        service.backend = backend
        with pytest.raises(DomainError) as caught:
            await service.create_uris(
                user_id=user_id,
                items=[UriDownloadInput("https://example.com/a"), UriDownloadInput("https://example.com/b")],
            )
        assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN
        assert len(backend.confirm_calls) == 2

        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            first = await repository.get_attempt(backend.submit_calls[0][0].attempt_id)
            second = await repository.get_attempt(backend.submit_calls[0][1].attempt_id)

        assert (first.status, first.submission_state) == (AttemptStatus.QUEUED, "submitted"), (
            f"first attempt submission_state={first.submission_state}"
        )
        assert (second.status, second.submission_state) == (AttemptStatus.QUEUED, "uncertain"), (
            f"second attempt submission_state={second.submission_state}"
        )


async def test_stop_failure_and_confirmation_state_are_visible(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
        )
        backend.stop_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")
        result = (await service.cancel(user_id=user_id, task_ids=[created[0].task_id]))[0]
        assert result.accepted is True
        assert result.stop_confirmed is False


async def _completed_attachment_with_existing_file_does_not_charge_twice(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
        from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
        from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/file")]
        )
        async with service.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file", digest="ab" * 32, size=10, storage_path="objects/file", now_ms=2,
            )
            await downloads.complete_attempt(created[0].attempt_id, content_id=content_id, now_ms=2)
        attached = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/file")]
        )
        assert attached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        async with service.uow_factory() as uow:
            await DownloadRepository(uow.connection).delete_history(
                user_id=other_id, task_id=attached[0].task_id, now_ms=3,
            )
        reattached = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/file")]
        )
        assert reattached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        async with service.uow_factory() as uow:
            assert (await QuotaRepository(uow.connection).get(other_id)).used_bytes == 10


# --- 回归：删文件只解绑 user_files，订阅仍是 completed；再提交不得判成 DUPLICATE 返回旧任务。 ---
async def _deleted_file_reattaches_or_recreates_instead_of_duplicate(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from sqlalchemy import update

        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
        from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
        from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
        from aria2deck.infrastructure.sqlite.schema import content_objects

        item = UriDownloadInput("https://example.com/file")
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        created = await service.create_uris(user_id=user_id, items=[item])
        async with service.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file", digest="ab" * 32, size=10, storage_path="objects/file", now_ms=2,
            )
            # 走真实入库路径：finalize 同一事务内完成订阅、挂引用、结算配额。
            attempt = await downloads.get_attempt(created[0].attempt_id)
            await downloads.begin_completion(
                attempt.id, expected_gid=attempt.gid, content_id=content_id, now_ms=2
            )
            await downloads.finalize_completion(attempt.id, expected_gid=attempt.gid, now_ms=2)
        # 他人也挂载同一内容：user 删文件后内容仍留在库里。
        assert (await service.create_uris(user_id=other_id, items=[item]))[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED

        # 仍持有文件：重复添加是幂等成功，返回原任务。
        assert (await service.create_uris(user_id=user_id, items=[item]))[0].outcome is RegistrationOutcome.DUPLICATE

        # 用户删文件：解绑引用并重算配额，内容仍在库（他人引用）。
        async with service.uow_factory() as uow:
            content = ContentRepository(uow.connection)
            file_id = await content.find_user_file(user_id=user_id, content_id=content_id)
            assert file_id is not None
            await content.remove_user_file(user_id=user_id, file_id=file_id)
            await QuotaRepository(uow.connection).rebuild(user_id)
        assert len(backend.submit_calls) == 1

        # 内容库有：直接重新挂载，不重新下载，配额重新计入。
        reattached = await service.create_uris(user_id=user_id, items=[item])
        assert reattached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert reattached[0].task_id != created[0].task_id
        assert len(backend.submit_calls) == 1
        async with service.uow_factory() as uow:
            content = ContentRepository(uow.connection)
            assert await content.find_user_file(user_id=user_id, content_id=content_id) is not None
            assert (await QuotaRepository(uow.connection).get(user_id)).used_bytes == 10

        # 内容进删除链后库里不再有：重新下载。
        async with service.uow_factory() as uow:
            content = ContentRepository(uow.connection)
            file_id = await content.find_user_file(user_id=user_id, content_id=content_id)
            assert file_id is not None
            await content.remove_user_file(user_id=user_id, file_id=file_id)
            await QuotaRepository(uow.connection).rebuild(user_id)
            await uow.connection.execute(
                update(content_objects).where(content_objects.c.id == content_id).values(deletion_state="pending_delete")
            )
        recreated = await service.create_uris(user_id=user_id, items=[item])
        assert recreated[0].outcome is RegistrationOutcome.CREATED
        assert recreated[0].task_id != created[0].task_id
        assert len(backend.submit_calls) == 2


# --- 回归：cancel 的网络停止不得持有 submission_lock，否则 aria2 不可达时 create / retry 全部挂起。 ---
async def _cancel_stop_runs_outside_submission_lock(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        class BlockingStopBackend(FakeSubmissionBackend):
            def __init__(self) -> None:
                super().__init__()
                self.stop_started = asyncio.Event()
                self.release_stop = asyncio.Event()

            async def stop(self, *, gid: str) -> None:
                self.stop_started.set()
                await self.release_stop.wait()

        backend = BlockingStopBackend()
        service.backend = backend
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/lock-a")]
        )
        cancelling = asyncio.create_task(
            service.cancel(user_id=user_id, task_ids=[created[0].task_id])
        )
        await backend.stop_started.wait()
        # cancel 已释放锁、正在锁外等 stop：另一任务的创建与提交必须能立即完成。
        creating = asyncio.create_task(
            service.create_uris(
                user_id=user_id, items=[UriDownloadInput("https://example.com/lock-b")]
            )
        )
        try:
            created_more = await asyncio.wait_for(creating, timeout=1)
        finally:
            backend.release_stop.set()
            cancelled = await cancelling
        assert created_more[0].outcome is RegistrationOutcome.CREATED
        assert cancelled[0].accepted is True
        assert cancelled[0].stop_confirmed is True


def test_cancel_stop_runs_outside_submission_lock(tmp_path: Path) -> None:
    asyncio.run(_cancel_stop_runs_outside_submission_lock(tmp_path))


class SlowPreflightClient:
    """首个请求挂起到 release：模拟慢预检，用于验证预检期间提交锁空闲。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def preflight(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        limits: PreflightLimits,
    ) -> PreflightOutcome:
        self.started.set()
        await self.release.wait()
        return PreflightOutcome(final_url=url, declared_size=None)


async def test_slow_preflight_does_not_hold_submission_lock(tmp_path: Path) -> None:
    """批量创建的预检在提交锁外：慢预检挂起期间，已有任务的取消仍能在 1 秒内完成。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/lock-a")]
        )
        slow = SlowPreflightClient()
        service.preflight.client = slow
        creating = asyncio.create_task(
            service.create_uris(
                user_id=user_id, items=[UriDownloadInput("https://example.com/lock-b")]
            )
        )
        await asyncio.wait_for(slow.started.wait(), timeout=1)
        try:
            cancelled = await asyncio.wait_for(
                service.cancel(user_id=user_id, task_ids=[created[0].task_id]), timeout=1
            )
        finally:
            slow.release.set()
            created_more = await creating
        assert cancelled[0].stop_confirmed is True
        assert created_more[0].outcome is RegistrationOutcome.CREATED


async def _cancel_reports_stop_confirmation_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/confirm-write")]
        )

        async def fail_mark(self: DownloadRepository, attempt_id: int) -> None:
            raise DomainError(ErrorCode.INVALID_STATE, "确认状态写入失败")

        monkeypatch.setattr(DownloadRepository, "mark_stop_confirmed", fail_mark)
        results = await service.cancel(user_id=user_id, task_ids=[created[0].task_id])
        assert results[0].accepted is False
        assert results[0].error_code == "invalid_state"


def test_cancel_reports_stop_confirmation_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(_cancel_reports_stop_confirmation_write_failure(tmp_path, monkeypatch))


async def test_unknown_size_live_join_has_zero_initial_reservation(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        await service.create_uris(user_id=user_id, items=[UriDownloadInput("https://example.com/shared")])
        joined = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/shared")]
        )
        assert joined[0].outcome is RegistrationOutcome.JOINED_LIVE
        assert len(backend.submit_calls) == 1
        async with service.uow_factory() as uow:
            from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository

            task = await DownloadRepository(uow.connection).get_task(
                user_id=other_id, task_id=joined[0].task_id,
            )
            assert task.reserved_bytes == 0


@pytest.mark.parametrize("shape", ["count", "gid", "confirm"])
def test_submission_shape_and_confirmation_failures_are_uncertain(tmp_path: Path, shape: str) -> None:
    asyncio.run(_submission_shape_and_confirmation_failures_are_uncertain(tmp_path, shape))


def test_non_uncertain_tracker_failure_is_not_mislabeled(tmp_path: Path) -> None:
    asyncio.run(_non_uncertain_tracker_failure_is_not_mislabeled(tmp_path))


def test_torrent_duplicate_shared_join_cancel_and_retry_create_new_attempt(tmp_path: Path) -> None:
    asyncio.run(_torrent_duplicate_shared_join_cancel_and_retry_create_new_attempt(tmp_path))


def test_create_batch_charges_once_for_duplicate_and_reports_rate_limit(tmp_path: Path) -> None:
    asyncio.run(_create_batch_charges_once_for_duplicate_and_reports_rate_limit(tmp_path))


def test_completed_attachment_with_existing_file_does_not_charge_twice(tmp_path: Path) -> None:
    asyncio.run(_completed_attachment_with_existing_file_does_not_charge_twice(tmp_path))


def test_deleted_file_reattaches_or_recreates_instead_of_duplicate(tmp_path: Path) -> None:
    asyncio.run(_deleted_file_reattaches_or_recreates_instead_of_duplicate(tmp_path))


async def test_torrent_recreate_rebuilds_detached_selection(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository

        payload = make_torrent([("a", 3), ("b", 5)])
        first = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[2]
        )
        await service.cancel(user_id=user_id, task_ids=[first.task_id])
        async with service.uow_factory() as uow:
            expired = await DownloadRepository(uow.connection).expire_history(
                cutoff_ms=2**63 - 1, now_ms=2
            )
            assert expired.detached_sources == 1

        recreated = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[2]
        )
        assert recreated.attempt_id != first.attempt_id
        submission = backend.submit_calls[-1][0]
        assert submission.attempt_id == recreated.attempt_id
        assert submission.source.payload != {}
        assert submission.source.selected_file_indexes == (2,)
        assert submission.source.detached_at_ms is None


async def test_initial_submission_and_recovery_share_one_lock(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "v2.db",
            download_directory=tmp_path / "downloads",
            static_directory=tmp_path / "static",
            debug=True,
        )
    )
    async with app.router.lifespan_context(app):
        view = await app.state.account_service.create_user(
            None,
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=None,
        )
        await app.state.supervisor.stop()
        install_offline_preflight(app.state.download_commands.preflight)

        class BlockingBackend(FakeSubmissionBackend):
            def __init__(self) -> None:
                super().__init__()
                self.confirm_default = False
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.second_submit = asyncio.Event()
                self.submit_entries = 0

            async def submit_many(self, submissions, *, trackers):
                self.submit_entries += 1
                if self.submit_entries == 2:
                    self.second_submit.set()
                if not self.started.is_set():
                    self.started.set()
                    await self.release.wait()
                for item in submissions:
                    self.confirm_results[item.gid] = True
                return await super().submit_many(submissions, trackers=trackers)

        backend = BlockingBackend()
        app.state.download_commands.backend = backend
        app.state.download_recovery.backend = backend
        app.state.download_recovery.lifecycle = None
        app.state.download_recovery.quota_repository_factory = None

        creating = asyncio.create_task(
            app.state.download_commands.create_uris(
                user_id=view.user.id,
                items=[UriDownloadInput("https://example.com/shared-lock")],
            )
        )
        await backend.started.wait()
        recovering = asyncio.create_task(app.state.download_recovery.recover())
        try:
            await asyncio.wait_for(backend.second_submit.wait(), timeout=0.05)
        except TimeoutError:
            pass
        backend.release.set()
        await asyncio.gather(creating, recovering)

        assert len(backend.submit_calls) == 1


@pytest.mark.parametrize("submission_state", ["planned", "uncertain"])
async def test_recovery_submission_finishes_before_cancel_stops_physical_gid(
    tmp_path: Path, submission_state: str
) -> None:
    async with recovery_runtime(tmp_path) as (commands, recovery, user_id):
        candidate = await seed_recovery_candidate(
            commands, user_id=user_id, submission_state=submission_state
        )
        backend = CoordinatedSubmissionBackend()
        commands.backend = backend
        recovery.backend = backend

        recovering = asyncio.create_task(recovery.recover_pending())
        await backend.confirm_started.wait()
        cancelling = asyncio.create_task(
            commands.cancel(user_id=user_id, task_ids=[candidate.task_id])
        )
        try:
            await asyncio.wait_for(asyncio.shield(cancelling), timeout=0.05)
        except TimeoutError:
            pass
        backend.release_confirm.set()
        await asyncio.gather(recovering, cancelling)

        assert backend.operations == [
            f"submit:{candidate.gid}",
            f"stop:{candidate.gid}",
        ]
        async with commands.uow_factory() as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(
                candidate.attempt_id
            )
            assert attempt.status is AttemptStatus.CANCELLED
            assert attempt.submission_state == "submitted"


@pytest.mark.parametrize("submission_state", ["planned", "uncertain"])
async def test_cancel_before_recovery_prevents_stale_candidate_submission(
    tmp_path: Path, submission_state: str
) -> None:
    async with recovery_runtime(tmp_path) as (commands, recovery, user_id):
        candidate = await seed_recovery_candidate(
            commands, user_id=user_id, submission_state=submission_state
        )
        backend = CoordinatedSubmissionBackend()
        commands.backend = backend
        recovery.backend = backend
        cancel_started = asyncio.Event()
        finish_cancel = asyncio.Event()

        class BlockingCancelUoW:
            def __init__(self, delegate) -> None:
                self.delegate = delegate

            async def __aenter__(self):
                cancel_started.set()
                await finish_cancel.wait()
                return await self.delegate.__aenter__()

            async def __aexit__(self, *args: object) -> None:
                await self.delegate.__aexit__(*args)

        original_uow_factory = commands.uow_factory
        commands.uow_factory = lambda: BlockingCancelUoW(original_uow_factory())
        cancelling = asyncio.create_task(
            commands.cancel(user_id=user_id, task_ids=[candidate.task_id])
        )
        await cancel_started.wait()
        recovering = asyncio.create_task(recovery.recover_pending())
        try:
            await asyncio.wait_for(backend.confirm_started.wait(), timeout=0.05)
        except TimeoutError:
            pass

        finish_cancel.set()
        await cancelling
        backend.release_confirm.set()
        report = await recovering

        assert report.recovered == 0
        assert backend.submit_calls == []
        # 停止确认幂等：cancel 锁外 stop 与 recover 的 stops 循环可能各调一次，结果必须收敛。
        assert set(backend.stop_calls) == (
            set() if submission_state == "planned" else {candidate.gid}
        )
        async with commands.uow_factory() as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(
                candidate.attempt_id
            )
            assert attempt.status is AttemptStatus.CANCELLED
            assert attempt.submission_state == (
                "planned" if submission_state == "planned" else "submitted"
            )


async def test_download_registration_counts_active_pack_physical_commitment(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        service.machine_space = FixedMachineSpace(100)
        service.settings = lambda: SystemSettings(min_free_disk=0)
        async with service.uow_factory() as uow:
            await PackRepository(uow.connection).create_job(
                owner_id=user_id,
                output_name="existing.zip",
                pack_format="zip",
                source_size=80,
                reserved_bytes=80,
                physical_reserved_bytes=80,
                delete_source=False,
                now_ms=1,
            )
        prepared = prepare_torrent_download(
            parse_torrent(make_torrent([("new.bin", 30)]))
        )

        with pytest.raises(DomainError) as caught:
            await service._register(user_id=user_id, prepared=prepared)

        assert caught.value.code is ErrorCode.PHYSICAL_SPACE_EXCEEDED
        async with service.uow_factory() as uow:
            assert (
                await DownloadRepository(uow.connection).find_live_attempt(
                    prepared.resource_key
                )
                is None
            )


async def test_join_and_completed_attach_add_no_new_physical_commitment(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository

        service.machine_space = FixedMachineSpace(100)
        service.settings = lambda: SystemSettings(min_free_disk=0)
        async with service.uow_factory() as uow:
            accounts = AccountRepository(uow.connection)
            other_id = await accounts.create_user(
                username="other",
                password_hash="cd" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
            third_id = await accounts.create_user(
                username="third",
                password_hash="ef" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
        payload = make_torrent([("shared.bin", 30)])
        created = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=None
        )
        service.machine_space = FixedMachineSpace(0)

        joined = await service.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=None
        )
        assert joined.outcome is RegistrationOutcome.JOINED_LIVE

        async with service.uow_factory() as uow:
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file",
                digest="ab" * 32,
                size=30,
                storage_path="objects/shared",
                now_ms=2,
            )
            await DownloadRepository(uow.connection).complete_attempt(
                created.attempt_id, content_id=content_id, now_ms=2
            )
        attached = await service.create_torrent(
            user_id=third_id, payload_base64=payload, selected_file_indexes=None
        )
        assert attached.outcome is RegistrationOutcome.ATTACHED_COMPLETED


# --- 回归（D7/D1）：allow_rename 是每次调用策略，进入 PreparedDownload 而不进共享 options ---
async def test_prepare_uri_download_carries_allow_rename_without_persisting_it(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, _user_id, _principal, _backend):
        async def prepare(uri: str, options: dict[str, object]):
            return await prepare_uri_download(
                plan_uri_download(uri, options),
                user_id=_user_id,
                preflight=service.preflight,
                max_bytes=service.settings().max_task_size,
            )

        strict = await prepare("https://example.com/policy.bin", {"out": "policy.bin", "allow_rename": False})
        assert strict.allow_rename is False
        assert "allow_rename" not in strict.options
        auto = await prepare("https://example.com/policy.bin", {"out": "policy.bin"})
        assert auto.allow_rename is True
        with pytest.raises(DomainError) as caught:
            plan_uri_download("https://example.com/policy.bin", {"allow_rename": "yes"})
        assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_attach_completed_rejects_overdraft_user_without_changing_usage(
    tmp_path: Path,
) -> None:
    """超额用户挂接他人已完成内容被拒，事务回滚不留 user_files，已用量不变。"""
    from sqlalchemy import text

    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
    from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
    from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
    from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=5, now_ms=1,
            )
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/file")]
        )
        async with service.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file", digest="ab" * 32, size=10, storage_path="objects/file", now_ms=2,
            )
            await downloads.complete_attempt(created[0].attempt_id, content_id=content_id, now_ms=2)
            await uow.connection.execute(
                text("UPDATE quota_accounts SET used_bytes = 8 WHERE user_id = :id"),
                {"id": other_id},
            )

        results = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/file")]
        )

        assert results[0].accepted is False
        assert results[0].error_code == "quota_exceeded"
        async with service.uow_factory() as uow:
            assert (await QuotaRepository(uow.connection).get(other_id)).used_bytes == 8
            assert (
                await ContentRepository(uow.connection).find_user_file(
                    user_id=other_id, content_id=content_id
                )
                is None
            )


async def test_case_variant_attaches_completed_attempt(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
        from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository

        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other",
                password_hash="cd" * 32,
                is_admin=False,
                is_initial_password=False,
                quota_bytes=None,
                now_ms=1,
            )
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("http://Example.com/a.zip")]
        )
        async with service.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file",
                digest="ab" * 32,
                size=10,
                storage_path="objects/a.zip",
                now_ms=2,
            )
            attempt = await downloads.get_attempt(created[0].attempt_id)
            await downloads.begin_completion(
                attempt.id, expected_gid=attempt.gid, content_id=content_id, now_ms=2
            )
            await downloads.finalize_completion(
                attempt.id, expected_gid=attempt.gid, now_ms=2
            )

        attached = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("http://example.com/a.zip")]
        )
        assert attached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert attached[0].attempt_id == created[0].attempt_id
        assert len(backend.submit_calls) == 1
        async with service.uow_factory() as uow:
            assert (
                await ContentRepository(uow.connection).find_user_file(
                    user_id=other_id, content_id=content_id
                )
            ) is not None


async def test_retry_of_legacy_magnet_source_joins_the_new_key_live_attempt(
    tmp_path: Path,
) -> None:
    """升级前 magnet:<sha256> 旧键来源的重试：写入键保持旧键，去重查询命中升级后的新键 live attempt。"""
    import hashlib
    import json

    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        info_hash = "ab" * 20
        magnet_uri = f"magnet:?xt=urn:btih:{info_hash}"
        legacy = "magnet:" + hashlib.sha256(f"magnet\0{magnet_uri}".encode()).hexdigest()
        new_key = f"bt:v1:{info_hash}:metadata"
        async with service.uow_factory() as uow:
            repo = DownloadRepository(uow.connection)
            legacy_source = await repo.create_source(
                kind="magnet", resource_key=legacy, payload_json=json.dumps({"uri": magnet_uri}),
                options_json="{}", selected_file_indexes_json=None, display_name=info_hash,
                display_uri=magnet_uri, now_ms=1,
            )
            legacy_attempt = await repo.create_attempt(
                source_id=legacy_source, resource_key=legacy, gid="0123456789abcdef", now_ms=1
            )
            await repo.mark_submitted(legacy_attempt)
            legacy_task = await repo.create_subscription(
                attempt_id=legacy_attempt, user_id=user_id, reserved_bytes=0,
                display_name=info_hash, display_uri=magnet_uri, now_ms=1,
            )
            await uow.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == legacy_attempt)
                .values(status=AttemptStatus.FAILED, finished_at_ms=2)
            )
            await uow.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == legacy_task)
                .values(status="failed", finished_at_ms=2)
            )
            new_source = await repo.create_source(
                kind="magnet", resource_key=new_key,
                payload_json=json.dumps({"uri": magnet_uri}),
                options_json="{}", selected_file_indexes_json=None, display_name=info_hash,
                display_uri=magnet_uri, now_ms=3,
            )
            new_attempt = await repo.create_attempt(
                source_id=new_source, resource_key=new_key, gid="fedcba0987654321", now_ms=3
            )
            await repo.mark_submitted(new_attempt)

        result = await service.retry(user_id=user_id, task_id=legacy_task)

        assert result.outcome is RegistrationOutcome.JOINED_LIVE
        assert result.attempt_id == new_attempt
        assert backend.submit_calls == []


# --- A3：HTTP 预检编排 ---


class HangingPreflightClient:
    """永远挂起的预检客户端：记录在途数，用于超时、取消与并发上限。"""

    def __init__(self) -> None:
        self.calls = 0
        self.inflight = 0
        self.max_inflight = 0
        self.call_added = asyncio.Event()
        self.urls: list[str] = []

    async def preflight(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        limits: PreflightLimits,
    ) -> PreflightOutcome:
        self.calls += 1
        self.urls.append(url)
        self.call_added.set()
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.Event().wait()
        finally:
            self.inflight -= 1


async def _source(preflight: HttpPreflight, url: str = "https://example.com/a") -> PreflightOutcome:
    return await preflight.source(
        user_id=1, url=url, headers={}, credentials=(None, None), max_bytes=0
    )


async def _user_source(
    preflight: HttpPreflight, user_id: int, url: str = "https://example.com/a"
) -> PreflightOutcome:
    return await preflight.source(
        user_id=user_id, url=url, headers={}, credentials=(None, None), max_bytes=0
    )


async def _wait_for_calls(client: HangingPreflightClient, count: int) -> None:
    while client.calls < count:
        client.call_added.clear()
        await asyncio.wait_for(client.call_added.wait(), timeout=1)


async def test_preflight_source_total_timeout_is_upstream_failure() -> None:
    """总时长超时归为上游故障（不是风控拒绝），超时后并发槽位归还。"""
    preflight = HttpPreflight(
        client=HangingPreflightClient(),
        limits=PreflightLimits(total_timeout_seconds=0.01),
    )
    with pytest.raises(DomainError) as caught:
        await _source(preflight)
    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert str(caught.value) == "上游预检超时"
    # 槽位已归还：换成立即返回的客户端后不再被信号量卡住。
    preflight.client = FakePreflightClient()
    assert (await asyncio.wait_for(_source(preflight), timeout=1)).final_url == "https://example.com/a"


async def test_preflight_source_cancellation_releases_slot() -> None:
    """调用方取消时 CancelledError 原样传播，且不占住并发槽位。"""
    preflight = HttpPreflight(client=HangingPreflightClient(), limits=PreflightLimits(concurrency=1))
    task = asyncio.create_task(_source(preflight))
    while preflight.client.calls == 0:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    preflight.client = FakePreflightClient()
    await asyncio.wait_for(_source(preflight), timeout=1)


async def test_preflight_source_respects_concurrency_limit() -> None:
    """进程级并发上限：concurrency=1 时后续来源排队等待，不并发打上游。"""
    client = HangingPreflightClient()
    preflight = HttpPreflight(client=client, limits=PreflightLimits(concurrency=1))
    tasks = [
        asyncio.create_task(_source(preflight, f"https://example.com/{index}"))
        for index in range(3)
    ]
    await asyncio.sleep(0.05)
    assert (client.calls, client.max_inflight) == (1, 1)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_preflight_user_limit_serializes_same_user_and_reclaims_idle_state() -> None:
    client = HangingPreflightClient()
    preflight = HttpPreflight(client=client)
    tasks = [
        asyncio.create_task(_user_source(preflight, 7, f"https://example.com/{index}"))
        for index in range(3)
    ]
    try:
        await _wait_for_calls(client, 1)
        await asyncio.sleep(0)
        assert (client.calls, client.max_inflight) == (1, 1)
        assert set(preflight._user_slots) == {7}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert preflight._user_slots == {}


async def test_preflight_user_limit_keeps_global_limit_across_five_users() -> None:
    client = HangingPreflightClient()
    preflight = HttpPreflight(client=client)
    tasks = [
        asyncio.create_task(_user_source(preflight, user_id, f"https://example.com/{user_id}"))
        for user_id in range(1, 6)
    ]
    try:
        await _wait_for_calls(client, 4)
        await asyncio.sleep(0)
        assert (client.calls, client.max_inflight) == (4, 4)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert preflight._user_slots == {}


async def test_preflight_user_limit_large_batch_does_not_block_another_user() -> None:
    """单用户并发 4 批、每批 30 任务 × 11 来源：旧逻辑会占满全局 4 槽饿死他人，
    新逻辑该用户同时只执行 1 个预检，另一用户立即进入执行。"""
    client = HangingPreflightClient()
    preflight = HttpPreflight(client=client)
    uris = tuple(f"https://batch.example/{index}" for index in range(30 * 11))
    batches = [
        asyncio.create_task(
            preflight.payload(user_id=1, uris=uris, options={}, max_bytes=0)
        )
        for _ in range(4)
    ]
    other = asyncio.create_task(_user_source(preflight, 2, "https://other.example/a"))
    try:
        await _wait_for_calls(client, 2)
        await asyncio.sleep(0)
        assert (client.calls, client.max_inflight) == (2, 2)
        assert sorted(client.urls) == ["https://batch.example/0", "https://other.example/a"]
        assert all(not task.done() for task in [*batches, other])
    finally:
        for task in [*batches, other]:
            task.cancel()
        await asyncio.gather(*batches, other, return_exceptions=True)
    assert preflight._user_slots == {}


async def test_preflight_user_limit_queue_timeout_releases_user_and_global_slots() -> None:
    client = HangingPreflightClient()
    preflight = HttpPreflight(
        client=client, limits=PreflightLimits(concurrency=1, total_timeout_seconds=10)
    )
    active = asyncio.create_task(_user_source(preflight, 1))
    await _wait_for_calls(client, 1)
    preflight.limits = PreflightLimits(concurrency=1, total_timeout_seconds=0.01)
    queued_user = asyncio.create_task(_user_source(preflight, 1, "https://example.com/queued-user"))
    queued_global = asyncio.create_task(_user_source(preflight, 2, "https://example.com/queued-global"))
    results = await asyncio.gather(queued_user, queued_global, return_exceptions=True)
    assert len(results) == 2
    for result in results:
        assert isinstance(result, DomainError)
        assert result.code is ErrorCode.UPSTREAM_FAILURE
        assert str(result) == "上游预检排队超时"
    assert client.calls == 1
    assert set(preflight._user_slots) == {1}

    active.cancel()
    with pytest.raises(asyncio.CancelledError):
        await active
    assert preflight._user_slots == {}
    preflight.client = FakePreflightClient()
    assert (await asyncio.wait_for(_user_source(preflight, 1), timeout=1)).declared_size is None
    assert (await asyncio.wait_for(_user_source(preflight, 2), timeout=1)).declared_size is None
    assert preflight._user_slots == {}


async def test_preflight_user_limit_waiting_cancellation_releases_state() -> None:
    client = HangingPreflightClient()
    preflight = HttpPreflight(client=client, limits=PreflightLimits(concurrency=1))
    active = asyncio.create_task(_user_source(preflight, 1))
    await _wait_for_calls(client, 1)
    queued_user = asyncio.create_task(_user_source(preflight, 1, "https://example.com/queued-user"))
    queued_global = asyncio.create_task(_user_source(preflight, 2, "https://example.com/queued-global"))
    await asyncio.sleep(0)
    queued_user.cancel()
    queued_global.cancel()
    await asyncio.gather(queued_user, queued_global, return_exceptions=True)
    assert set(preflight._user_slots) == {1}

    active.cancel()
    await asyncio.gather(active, return_exceptions=True)
    assert preflight._user_slots == {}


def test_preflight_user_limit_default_total_budget_remains_60_seconds() -> None:
    """基线保护：60 秒是旧默认值，本用例在 A2 修复前也通过，不属于回归用例。"""
    assert PreflightLimits().total_timeout_seconds == 60.0


async def test_preflight_user_limit_timeout_allows_later_batch_items(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        client = HangingPreflightClient()
        service.preflight.client = client
        service.preflight.limits = PreflightLimits(total_timeout_seconds=10)
        active = asyncio.create_task(
            service.create_uris(
                user_id=user_id,
                items=[UriDownloadInput("https://example.com/active")],
            )
        )
        await _wait_for_calls(client, 1)
        service.preflight.limits = PreflightLimits(total_timeout_seconds=0.01)
        try:
            results = await service.create_uris(
                user_id=user_id,
                items=[
                    UriDownloadInput("https://example.com/queued"),
                    UriDownloadInput("magnet:?xt=urn:btih:" + "cd" * 20),
                ],
            )
        finally:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)

        assert len(results) == 2
        assert results[0].accepted is False
        assert results[0].error_code == ErrorCode.UPSTREAM_FAILURE.value
        assert results[0].message == "上游预检排队超时（主地址）"
        assert results[1].accepted is True
        assert service.preflight._user_slots == {}


async def test_preflight_source_adds_basic_auth_unless_user_supplies_authorization() -> None:
    """http-user/http-passwd 转成 Basic 认证；用户已给 Authorization 时不覆盖。"""
    client = FakePreflightClient()
    preflight = HttpPreflight(client=client)
    await preflight.source(
        user_id=1, url="https://example.com/a", headers={}, credentials=("alice", "pw"), max_bytes=0
    )
    await preflight.source(
        user_id=1,
        url="https://example.com/b",
        headers={"Authorization": "Bearer t"},
        credentials=("alice", None),
        max_bytes=0,
    )
    expected = "Basic " + base64.b64encode(b"alice:pw").decode()
    assert client.calls == [
        ("https://example.com/a", {"Authorization": expected}),
        ("https://example.com/b", {"Authorization": "Bearer t"}),
    ]


@pytest.mark.parametrize(
    ("error", "expected_message"),
    [
        (
            DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址"),
            "被风控拒绝添加的任务：目标地址不是公网地址（第 1 个镜像）",
        ),
        (
            DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限"),
            "被风控拒绝添加的任务：下载超过系统单任务大小上限（第 1 个镜像）",
        ),
        (
            DomainError(ErrorCode.UPSTREAM_FAILURE, "上游预检超时"),
            "上游预检超时（第 1 个镜像）",
        ),
    ],
)
async def test_preflight_payload_labels_failed_source_and_separates_risk_control(
    error: DomainError, expected_message: str
) -> None:
    """失败 message 带来源序号；只有风控类带「被风控拒绝添加的任务」前缀。"""
    client = FakePreflightClient()
    client.errors = {"https://mirror.example/a": error}
    preflight = HttpPreflight(client=client)
    with pytest.raises(DomainError) as caught:
        await preflight.payload(
            user_id=1,
            uris=("https://example.com/a", "https://mirror.example/a"),
            options={},
            max_bytes=0,
        )
    assert (caught.value.code, str(caught.value)) == (error.code, expected_message)


async def test_preflight_payload_rejects_whole_task_when_any_mirror_fails() -> None:
    """任一镜像违规即整条拒绝：不剔除单个镜像后部分提交。"""
    client = FakePreflightClient()
    client.errors = {"https://bad.example/a": DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址")}
    preflight = HttpPreflight(client=client)
    with pytest.raises(DomainError):
        await preflight.payload(
            user_id=1,
            uris=("https://example.com/a", "https://ok.example/a", "https://bad.example/a"),
            options={},
            max_bytes=0,
        )
    assert [url for url, _ in client.calls] == [
        "https://example.com/a",
        "https://ok.example/a",
        "https://bad.example/a",
    ]


# --- A3：旧键回查与同一最终 URL 去重 ---


LEGACY_OPTIONS = {"headers": {}, "mirrors": []}


async def _seed_legacy_completed(
    service: DownloadCommandService, *, uri: str, mirrors: list[str]
) -> int:
    """升级前以原始 URL 为键完成的 HTTP 任务：旧键 source + completed attempt。"""
    from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository

    legacy_key = legacy_http_resource_key(uri, {**LEGACY_OPTIONS, "mirrors": mirrors})
    async with service.uow_factory() as uow:
        repo = DownloadRepository(uow.connection)
        content_id = await ContentRepository(uow.connection).create_object(
            kind="file", digest="ab" * 32, size=10, storage_path="objects/legacy", now_ms=1
        )
        source_id = await repo.create_source(
            kind="http",
            resource_key=legacy_key,
            payload_json='{"uris":["' + uri + '"]}',
            options_json=payload_json({**LEGACY_OPTIONS, "mirrors": mirrors}),
            selected_file_indexes_json=None,
            display_name="legacy.bin",
            display_uri=uri,
            now_ms=1,
        )
        attempt_id = await repo.create_attempt(
            source_id=source_id, resource_key=legacy_key, gid="fedcba9876543210", now_ms=1
        )
        attempt = await repo.get_attempt(attempt_id)
        await repo.begin_completion(
            attempt_id, expected_gid=attempt.gid, content_id=content_id, now_ms=2
        )
        await repo.finalize_completion(attempt_id, expected_gid=attempt.gid, now_ms=2)
    return attempt_id


async def test_legacy_key_completed_attempt_is_attached_without_redownload(tmp_path: Path) -> None:
    """升级前以原始 URL 完成的任务再次添加：新键未命中后按 lookup_keys 回查旧键挂接。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        attempt_id = await _seed_legacy_completed(
            service, uri="https://example.com/legacy.zip", mirrors=["https://mirror.example/legacy.zip"]
        )
        result = await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput(
                "https://example.com/legacy.zip",
                {"mirrors": ["https://mirror.example/legacy.zip"]},
            )],
        )
        assert result[0].accepted is True
        assert result[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert result[0].attempt_id == attempt_id
        assert backend.submit_calls == []


async def test_legacy_key_without_match_creates_new_key_task(tmp_path: Path) -> None:
    """旧键无命中且新键无命中：按新键创建，提交的载荷带预检标记与原始地址。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        result = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/fresh.zip")]
        )
        assert result[0].outcome is RegistrationOutcome.CREATED
        submitted = backend.submit_calls[0][0]
        assert submitted.source.resource_key != legacy_http_resource_key(
            "https://example.com/fresh.zip", LEGACY_OPTIONS
        )
        assert submitted.source.payload == {
            "uris": ["https://example.com/fresh.zip"],
            "original_uris": ["https://example.com/fresh.zip"],
            "preflighted": True,
            "declared_size": None,
        }


async def test_new_key_completed_content_is_attached_before_legacy_lookup(tmp_path: Path) -> None:
    """新键已有完成内容时直接挂接新键，不去旧键找。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository

        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/new.zip")]
        )
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
            downloads = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file", digest="cd" * 32, size=10, storage_path="objects/new", now_ms=2
            )
            attempt = await downloads.get_attempt(created[0].attempt_id)
            await downloads.begin_completion(
                attempt.id, expected_gid=attempt.gid, content_id=content_id, now_ms=2
            )
            await downloads.finalize_completion(attempt.id, expected_gid=attempt.gid, now_ms=2)

        again = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/new.zip")]
        )
        assert again[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert again[0].attempt_id == created[0].attempt_id
        assert len(backend.submit_calls) == 1


async def test_legacy_key_live_attempt_is_joined_without_new_download(tmp_path: Path) -> None:
    """升级前仍在下载的旧键任务：新键注册按 lookup_keys 命中旧键 live attempt 并加入，不重复下载。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        legacy_key = legacy_http_resource_key("https://example.com/live.zip", LEGACY_OPTIONS)
        async with service.uow_factory() as uow:
            from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

            repo = DownloadRepository(uow.connection)
            source_id = await repo.create_source(
                kind="http", resource_key=legacy_key,
                payload_json='{"uris":["https://example.com/live.zip"]}',
                options_json=payload_json(LEGACY_OPTIONS), selected_file_indexes_json=None,
                display_name="live.zip", display_uri="https://example.com/live.zip", now_ms=1,
            )
            attempt_id = await repo.create_attempt(
                source_id=source_id, resource_key=legacy_key, gid="0123456789abcdef", now_ms=1
            )
            await repo.mark_submitted(attempt_id)
            legacy_task = await repo.create_subscription(
                attempt_id=attempt_id, user_id=user_id, reserved_bytes=0,
                display_name="live.zip", display_uri="https://example.com/live.zip", now_ms=1,
            )
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        assert legacy_task > 0

        joined = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/live.zip")]
        )
        assert joined[0].outcome is RegistrationOutcome.JOINED_LIVE
        assert joined[0].attempt_id == attempt_id
        assert backend.submit_calls == []


async def test_retry_of_legacy_http_source_preflights_before_resubmitting(tmp_path: Path) -> None:
    """升级前失败的旧键 HTTP 任务重试：先预检改写载荷再提交，写入键保持旧键，去重带上新键。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        legacy_key = legacy_http_resource_key("https://example.com/old.zip", LEGACY_OPTIONS)
        async with service.uow_factory() as uow:
            from sqlalchemy import update

            from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

            repo = DownloadRepository(uow.connection)
            source_id = await repo.create_source(
                kind="http", resource_key=legacy_key,
                payload_json='{"uris":["https://example.com/old.zip"]}',
                options_json=payload_json(LEGACY_OPTIONS), selected_file_indexes_json=None,
                display_name="old.zip", display_uri="https://example.com/old.zip", now_ms=1,
            )
            attempt_id = await repo.create_attempt(
                source_id=source_id, resource_key=legacy_key, gid="0123456789abcdef", now_ms=1
            )
            task_id = await repo.create_subscription(
                attempt_id=attempt_id, user_id=user_id, reserved_bytes=0,
                display_name="old.zip", display_uri="https://example.com/old.zip", now_ms=1,
            )
            await uow.connection.execute(
                update(download_attempts).where(download_attempts.c.id == attempt_id)
                .values(status=AttemptStatus.FAILED, finished_at_ms=2)
            )
            await uow.connection.execute(
                update(task_subscriptions).where(task_subscriptions.c.id == task_id)
                .values(status="failed", finished_at_ms=2)
            )

        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        client.final_urls = {"https://example.com/old.zip": "https://cdn.example/old.zip"}
        client.sizes = {"https://example.com/old.zip": 42}

        result = await service.retry(user_id=user_id, task_id=task_id)

        assert result.outcome is RegistrationOutcome.CREATED
        submitted = backend.submit_calls[-1][0]
        assert submitted.source.resource_key == legacy_key
        assert submitted.source.payload["preflighted"] is True
        assert submitted.source.payload["uris"] == ["https://cdn.example/old.zip"]
        assert submitted.source.payload["original_uris"] == ["https://example.com/old.zip"]
        assert submitted.source.payload["declared_size"] == 42


async def test_retry_of_legacy_http_source_surfaces_preflight_rejection(tmp_path: Path) -> None:
    """旧键任务重试时来源已变成私网：预检拒绝以风控语义返回，不提交 aria2。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        legacy_key = legacy_http_resource_key("https://example.com/bad.zip", LEGACY_OPTIONS)
        async with service.uow_factory() as uow:
            from sqlalchemy import update

            from aria2deck.infrastructure.sqlite.schema import task_subscriptions

            repo = DownloadRepository(uow.connection)
            source_id = await repo.create_source(
                kind="http", resource_key=legacy_key,
                payload_json='{"uris":["https://example.com/bad.zip"]}',
                options_json=payload_json(LEGACY_OPTIONS), selected_file_indexes_json=None,
                display_name="bad.zip", display_uri="https://example.com/bad.zip", now_ms=1,
            )
            attempt_id = await repo.create_attempt(
                source_id=source_id, resource_key=legacy_key, gid="0123456789abcdef", now_ms=1
            )
            task_id = await repo.create_subscription(
                attempt_id=attempt_id, user_id=user_id, reserved_bytes=0,
                display_name="bad.zip", display_uri="https://example.com/bad.zip", now_ms=1,
            )
            await uow.connection.execute(
                update(task_subscriptions).where(task_subscriptions.c.id == task_id)
                .values(status="failed", finished_at_ms=2)
            )

        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        client.errors = {
            "https://example.com/bad.zip": DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址")
        }

        with pytest.raises(DomainError) as caught:
            await service.retry(user_id=user_id, task_id=task_id)
        assert caught.value.code is ErrorCode.PERMISSION_DENIED
        assert str(caught.value).startswith("被风控拒绝添加的任务：")
        assert backend.submit_calls == []


# --- A3：预检拒绝在命令层的可见结果 ---


@pytest.mark.parametrize(
    ("item", "code", "is_risk_control", "label"),
    [
        (
            UriDownloadInput("http://127.0.0.1/private"),
            "permission_denied",
            True,
            "主地址",
        ),
        (
            UriDownloadInput(
                "https://example.com/a", {"mirrors": ["https://ok.example/a", "http://10.0.0.1/x"]}
            ),
            "permission_denied",
            True,
            "第 2 个镜像",
        ),
        (
            UriDownloadInput("https://example.com/a", {"mirrors": ["https://big.example/a"]}),
            "task_too_large",
            True,
            "第 1 个镜像",
        ),
        (UriDownloadInput("https://slow.example/a"), "upstream_failure", False, "主地址"),
    ],
)
async def test_preflight_reject_is_per_item_failure_without_attempt_or_submission(
    tmp_path: Path,
    item: UriDownloadInput,
    code: str,
    is_risk_control: bool,
    label: str,
) -> None:
    """风控拒绝与预检超时都是逐项失败：无 attempt/source/订阅行，不提交 aria2。

    私网字面量在真实客户端里由 validate_public_url 拒绝；这里用替身按 URL 注入同一错误，
    只验证命令层对预检失败的处置。
    """
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from sqlalchemy import func, select

        from aria2deck.infrastructure.sqlite.schema import (
            download_attempts,
            download_sources,
            task_subscriptions,
        )

        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        client.errors = {
            "http://127.0.0.1/private": DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址"),
            "http://10.0.0.1/x": DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址"),
            "https://slow.example/a": DomainError(ErrorCode.UPSTREAM_FAILURE, "上游预检超时"),
        }
        client.sizes = {"https://big.example/a": 10**12}

        results = await service.create_uris(
            user_id=user_id, items=[item, UriDownloadInput("https://example.com/other")]
        )

        rejected = results[0]
        assert rejected.accepted is False
        assert (rejected.task_id, rejected.attempt_id, rejected.outcome) == (None, None, None)
        assert rejected.error_code == code
        assert rejected.message is not None
        assert rejected.message.endswith(f"（{label}）")
        assert rejected.message.startswith("被风控拒绝添加的任务：") is is_risk_control
        # 同批其余条目照常提交；被拒绝项没有留下任何行。
        assert results[1].accepted is True
        assert len(backend.submit_calls) == 1
        async with service.uow_factory() as uow:
            sources = await uow.connection.execute(select(func.count()).select_from(download_sources))
            attempts = await uow.connection.execute(select(func.count()).select_from(download_attempts))
            subscriptions = await uow.connection.execute(
                select(func.count()).select_from(task_subscriptions)
            )
        assert (sources.scalar(), attempts.scalar(), subscriptions.scalar()) == (1, 1, 1)


async def test_declared_size_reserves_quota_and_is_capped_by_max_task_size(tmp_path: Path) -> None:
    """预检的可信大小进入 total_bytes：参与配额预留与单任务上限。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from dataclasses import replace as dc_replace

        from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        client.sizes = {"https://example.com/sized.bin": 500}

        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/sized.bin")]
        )
        assert created[0].outcome is RegistrationOutcome.CREATED
        async with service.uow_factory() as uow:
            attempt = await DownloadRepository(uow.connection).get_attempt(created[0].attempt_id)
            quota = await QuotaRepository(uow.connection).get(user_id)
        assert (attempt.total_length, attempt.physical_reserved_bytes) == (500, 500)
        assert quota.reserved_bytes == 500

        limited = dc_replace(service.settings(), max_task_size=100)
        service.settings = lambda: limited
        backend.submit_calls.clear()
        oversized = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/sized.bin", {"out": "sized"})]
        )
        assert oversized[0].accepted is False
        assert oversized[0].error_code == "task_too_large"
        assert oversized[0].message is not None
        assert oversized[0].message.startswith("被风控拒绝添加的任务：")
        assert backend.submit_calls == []


async def test_final_url_identity_shares_task_across_original_urls(tmp_path: Path) -> None:
    """不同原始 URL 预检到同一最终 URL：共享同一任务，各自显示自己的原始地址。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        client.final_urls = {
            "https://example.com/a": "https://cdn.example/x?v=2",
            "https://example.net/b": "https://cdn.example/x?v=2",
        }

        first = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/a")]
        )
        second = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.net/b")]
        )
        same_user = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.net/b")]
        )

        assert first[0].outcome is RegistrationOutcome.CREATED
        assert second[0].outcome is RegistrationOutcome.JOINED_LIVE
        assert second[0].attempt_id == first[0].attempt_id
        assert same_user[0].outcome is RegistrationOutcome.DUPLICATE
        assert same_user[0].task_id == first[0].task_id
        assert len(backend.submit_calls) == 1
        submitted = backend.submit_calls[0][0]
        assert submitted.source.payload["uris"] == ["https://cdn.example/x?v=2"]
        assert submitted.source.payload["original_uris"] == ["https://example.com/a"]
        async with service.uow_factory() as uow:
            repo = DownloadRepository(uow.connection)
            own = await repo.get_task(user_id=user_id, task_id=first[0].task_id)
            other = await repo.get_task(user_id=other_id, task_id=second[0].task_id)
        assert (own.display_uri, other.display_uri) == ("https://example.com/a", "https://example.net/b")


async def test_preflight_carries_user_headers_and_basic_auth(tmp_path: Path) -> None:
    """预检请求带用户头；http-user/http-passwd 转成 Basic 认证发给上游。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        client = service.preflight.client
        assert isinstance(client, FakePreflightClient)
        await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput(
                "https://example.com/authed",
                {"headers": {"X-Auth": "t"}, "http-user": "alice", "http-passwd": "pw"},
            )],
        )
        assert client.calls == [
            (
                "https://example.com/authed",
                {"x-auth": "t", "Authorization": "Basic " + base64.b64encode(b"alice:pw").decode()},
            )
        ]


# --- A4：种子解析在事件循环外执行 ---


def _block_torrent_parse(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """把线程边界里的真实 parse_torrent 包成「先报已开始、再等放行」：解析未返回时事件循环必须仍能跑。"""
    real = torrent_parsing.parse_torrent
    started = threading.Event()
    release = threading.Event()

    def wrapper(
        payload_base64: str,
        selected_file_indexes: list[int] | tuple[int, ...] | None = None,
    ) -> TorrentMetadata:
        started.set()
        assert release.wait(timeout=5), "测试未放行种子解析"
        return real(payload_base64, selected_file_indexes)

    monkeypatch.setattr(torrent_parsing, "parse_torrent", wrapper)
    return started, release


async def _assert_loop_runs_while_parse_blocked(
    call: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch
) -> object:
    """发起 call，等解析线程报已开始后跑探测器；放行前探测器必须已自增。"""
    started, release = _block_torrent_parse(monkeypatch)
    ticks = 0

    async def probe() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    task = asyncio.create_task(call())
    await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=6)
    prober = asyncio.create_task(probe())
    try:
        await asyncio.sleep(0.05)
        assert ticks >= 1, "种子解析未返回时事件循环被阻塞"
    finally:
        release.set()
        prober.cancel()
    return await asyncio.wait_for(task, timeout=6)


async def test_offload_preview_parse_keeps_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        metadata = await _assert_loop_runs_while_parse_blocked(
            lambda: service.preview_torrent(user_id=user_id, payload_base64=make_torrent()),
            monkeypatch,
        )
    assert isinstance(metadata, TorrentMetadata)


async def test_offload_create_parse_keeps_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        result = await _assert_loop_runs_while_parse_blocked(
            lambda: service.create_torrent(
                user_id=user_id,
                payload_base64=make_torrent(),
                selected_file_indexes=None,
            ),
            monkeypatch,
        )
    assert result.accepted is True
    assert len(backend.submit_calls) == 1


async def test_offload_retry_parse_keeps_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        created = await service.create_torrent(
            user_id=user_id, payload_base64=make_torrent(), selected_file_indexes=None
        )
        async with service.uow_factory() as uow:
            from sqlalchemy import update

            from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

            attempt = await DownloadRepository(uow.connection).get_attempt(created.attempt_id)
            await uow.connection.execute(
                update(download_attempts).where(download_attempts.c.id == attempt.id)
                .values(status=AttemptStatus.FAILED, finished_at_ms=2)
            )
            await uow.connection.execute(
                update(task_subscriptions).where(task_subscriptions.c.id == created.task_id)
                .values(status="failed", finished_at_ms=2)
            )
        result = await _assert_loop_runs_while_parse_blocked(
            lambda: service.retry(user_id=user_id, task_id=created.task_id), monkeypatch
        )
    assert result.accepted is True
    assert result.outcome is RegistrationOutcome.CREATED


# --- B4：活跃打包输出名计入下载注册的占用定义（pack-first 与共享下载多订阅者） ---


async def _pack_occupancy_pack_first_pending(tmp_path: Path) -> None:
    """pack-first：PENDING 打包 archive.zip 占名，新下载同 basename 得到 archive (2).zip。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        async with service.uow_factory() as uow:
            await PackRepository(uow.connection).create_job(
                owner_id=user_id, output_name="archive.zip", pack_format="zip",
                source_size=1, reserved_bytes=1, physical_reserved_bytes=1,
                delete_source=False, now_ms=1, signature="pack-sig-pending",
            )
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/archive.zip")]
        )
        assert created[0].task_id is not None
        async with service.uow_factory() as uow:
            task = await DownloadRepository(uow.connection).get_task(user_id=user_id, task_id=created[0].task_id)
            assert task.name == "archive (2).zip"


async def _pack_occupancy_pack_first_packing(tmp_path: Path) -> None:
    """pack-first：PACKING 打包 archive.zip 同样占名（不只 PENDING）。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        from sqlalchemy import update

        from aria2deck.infrastructure.sqlite.schema import pack_jobs

        async with service.uow_factory() as uow:
            pack_id = await PackRepository(uow.connection).create_job(
                owner_id=user_id, output_name="archive.zip", pack_format="zip",
                source_size=1, reserved_bytes=1, physical_reserved_bytes=1,
                delete_source=False, now_ms=1, signature=None,
            )
            await uow.connection.execute(
                update(pack_jobs).where(pack_jobs.c.id == pack_id).values(status="packing")
            )
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/archive.zip")]
        )
        assert created[0].task_id is not None
        async with service.uow_factory() as uow:
            task = await DownloadRepository(uow.connection).get_task(user_id=user_id, task_id=created[0].task_id)
            assert task.name == "archive (2).zip"


async def _pack_occupancy_shared_download_subscribers(tmp_path: Path) -> None:
    """共享下载多订阅者：A 已完成 report.pdf，B 新订阅不占 A 的名，两边同名互不影响。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository

        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/report.pdf")]
        )
        async with service.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            content = ContentRepository(uow.connection)
            content_id = await content.create_object(
                kind="file", digest="ab" * 32, size=8, storage_path="objects/report", now_ms=2,
            )
            await downloads.complete_attempt(created[0].attempt_id, content_id=content_id, now_ms=2)
            await content.add_user_file(
                user_id=user_id, content_id=content_id, display_name="report.pdf", now_ms=2
            )
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        attached = await service.create_uris(
            user_id=other_id, items=[UriDownloadInput("https://example.com/report.pdf")]
        )
        assert attached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert attached[0].task_id is not None
        async with service.uow_factory() as uow:
            task = await DownloadRepository(uow.connection).get_task(user_id=other_id, task_id=attached[0].task_id)
            assert task.name == "report.pdf"
        # A 的 user_file 与订阅不受影响，B 的引用独立建立。
        async with service.uow_factory() as uow:
            content = ContentRepository(uow.connection)
            a_file = await content.find_user_file(user_id=user_id, content_id=content_id)
            b_file = await content.find_user_file(user_id=other_id, content_id=content_id)
            assert a_file is not None and b_file is not None and a_file != b_file
            assert (await content.get_user_file(user_id=user_id, file_id=a_file)).display_name == "report.pdf"
            assert (await content.get_user_file(user_id=other_id, file_id=b_file)).display_name == "report.pdf"


def test_pack_occupancy_pack_first_pending(tmp_path: Path) -> None:
    asyncio.run(_pack_occupancy_pack_first_pending(tmp_path))


def test_pack_occupancy_pack_first_packing(tmp_path: Path) -> None:
    asyncio.run(_pack_occupancy_pack_first_packing(tmp_path))


def test_pack_occupancy_shared_download_subscribers(tmp_path: Path) -> None:
    asyncio.run(_pack_occupancy_shared_download_subscribers(tmp_path))

async def test_follow_cancel_or_retry_pending_cancel_marks_cancelled(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, _follow, attempt, _payload = await pending_selection(service, user_id, backend)
        result = await service.cancel(user_id=user_id, task_ids=[pending.task_id])
        assert result[0].accepted is True
        assert backend.stop_calls == [attempt.gid]
        async with service.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.CANCELLED


async def test_follow_cancel_or_retry_confirmed_bt_cancel_marks_cancelled(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        await service.cancel(user_id=user_id, task_ids=[pending.task_id])
        async with service.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                pending.task_id
            )
        assert record.state is FollowState.CANCELLED
        assert backend.stop_calls == [attempt.gid]


async def test_follow_cancel_or_retry_pending_retry_creates_new_pending(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        await service.cancel(user_id=user_id, task_ids=[pending.task_id])
        retried = await service.retry(user_id=user_id, task_id=pending.task_id)
        assert retried.accepted is True
        assert retried.task_id != pending.task_id
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(retried.task_id)
            attempt = await repository.get_attempt(retried.attempt_id)
        assert record.state is FollowState.PENDING_SELECTION
        assert record.bt_task_id == retried.task_id
        assert attempt.error_code == "selection_paused"
        # 置 PENDING_SELECTION 的 retarget 不清 requires_selection：再取消再重试仍要先选文件。
        assert record.requires_selection is True
        # 运行期由轮询把 aria2 侧的 paused 写回数据库；worker 已停，这里手动同步，
        # 并把文件清单快照挂到重试后的新 GID。
        backend.snapshots[attempt.gid] = DownloadObservation(
            gid=attempt.gid,
            observed_at_ms=1,
            status="paused",
            download_speed=0,
            upload_speed=0,
            peer_count=0,
            connection_count=0,
            total_length=8,
            files=(
                ObservedFile("a.bin", 3, 0, True, "bundle/a.bin", 1),
                ObservedFile("b.bin", 5, 0, True, "bundle/b.bin", 2),
            ),
        )
        from sqlalchemy import update

        from aria2deck.infrastructure.sqlite.schema import download_attempts, task_subscriptions

        async with service.uow_factory() as uow:
            await uow.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == attempt.id)
                .values(status=AttemptStatus.PAUSED)
            )
            await uow.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == retried.task_id)
                .values(status="paused")
            )
        # 同 source 留着已取消的旧尝试（pending 键），确认选择改键必须把它一起带走。
        confirmed = await follow.confirm_selection(
            user_id=user_id, task_id=retried.task_id, selected_file_indexes=[1]
        )
        assert confirmed.accepted is True
        async with service.uow_factory() as uow:
            record = await DownloadRepository(uow.connection).get_follow_for_task(
                retried.task_id
            )
        assert record.state is FollowState.FOLLOWED


@pytest.mark.parametrize("requires_selection", [False, True])
async def test_follow_cancel_or_retry_failed_bt_retry_updates_link(
    tmp_path: Path, requires_selection: bool
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        if requires_selection:
            # 先选文件的 BT 任务：确认选择走到 followed 后失败，重试以已选文件集直接提交，
            # 不得回到等待选择。
            pending, follow, attempt, _payload = await pending_selection(
                service, user_id, backend
            )
            confirmed = await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
            assert confirmed.accepted is True
            failed_attempt_id, failed_task_id = attempt.id, pending.task_id
        else:
            payload = make_torrent([("a.bin", 3)], name="bundle")
            target = await service.create_torrent(
                user_id=user_id, payload_base64=payload, selected_file_indexes=None
            )
            metadata = parse_torrent(payload)
            async with service.uow_factory() as uow:
                await DownloadRepository(uow.connection).create_follow(
                    source_attempt_id=target.attempt_id,
                    user_id=user_id,
                    state=FollowState.FOLLOWED,
                    info_hash=metadata.info_hash,
                    source_uri=None,
                    file_count=1,
                    bt_task_id=target.task_id,
                    source_content_id=None,
                    requires_selection=False,
                    source_delivered=False,
                    error_code=None,
                    now_ms=1,
                )
            failed_attempt_id, failed_task_id = target.attempt_id, target.task_id
        async with service.uow_factory() as uow:
            await DownloadRepository(uow.connection).fail_attempt(
                failed_attempt_id, error_code="aria2_error", now_ms=2
            )
        retried = await service.retry(user_id=user_id, task_id=failed_task_id)
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(retried.task_id)
            attempt = await repository.get_attempt(retried.attempt_id)
        assert record.state is FollowState.FOLLOWED
        assert record.bt_task_id == retried.task_id
        assert record.requires_selection is False
        assert attempt.error_code == "admission_paused"


@pytest.mark.parametrize("snapshot_status", ["error", "removed"])
async def test_follow_task_failed_error_or_removed_snapshot_closes_pending_follow(
    tmp_path: Path, snapshot_status: str
) -> None:
    """待选择 BT 任务被 aria2 报错或移除：follow 当轮收口为 failed，bt_task_id 保留供重试沿用。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        lifecycle = service.attempt_broadcast
        pending, _follow, attempt, _payload = await pending_selection(service, user_id, backend)

        await lifecycle.reconcile(
            DownloadObservation(
                gid=attempt.gid,
                observed_at_ms=2,
                status=snapshot_status,
                download_speed=0,
                upload_speed=0,
                peer_count=0,
                connection_count=0,
                total_length=8,
            )
        )

        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(pending.task_id)
            failed_attempt = await repository.get_attempt(attempt.id)
        assert record.state is FollowState.FAILED
        assert record.bt_task_id == pending.task_id
        assert failed_attempt.status is AttemptStatus.FAILED
        assert failed_attempt.error_code == f"aria2_{snapshot_status}"


async def test_follow_task_failed_missing_gid_closes_pending_follow(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        lifecycle = service.attempt_broadcast
        pending, _follow, attempt, _payload = await pending_selection(service, user_id, backend)
        del backend.snapshots[attempt.gid]

        await lifecycle._confirm_missing(attempt)

        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(pending.task_id)
            failed_attempt = await repository.get_attempt(attempt.id)
        assert record.state is FollowState.FAILED
        assert record.bt_task_id == pending.task_id
        assert failed_attempt.status is AttemptStatus.FAILED
        assert failed_attempt.error_code == "aria2_gid_missing"


async def test_confirm_selection_rolls_back_when_cancel_wins_during_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        original_snapshot = follow.backend.snapshot
        snapshot_started = asyncio.Event()
        release_snapshot = asyncio.Event()

        async def guarded_snapshot(*, gid: str, attempt_id: int) -> DownloadObservation | None:
            snapshot_started.set()
            await release_snapshot.wait()
            return await original_snapshot(gid=gid, attempt_id=attempt_id)

        monkeypatch.setattr(follow.backend, "snapshot", guarded_snapshot)
        confirmation = asyncio.create_task(
            follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        )
        await asyncio.wait_for(snapshot_started.wait(), timeout=1)
        cancelled = await service.cancel(user_id=user_id, task_ids=[pending.task_id])
        assert cancelled[0].accepted is True
        release_snapshot.set()

        try:
            await confirmation
        except DomainError as error:
            assert error.code is ErrorCode.STALE_EVENT

        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(pending.task_id)
            changed_attempt = await repository.get_attempt(attempt.id)
        assert record.state is FollowState.CANCELLED
        assert changed_attempt.status is AttemptStatus.CANCELLED
        assert backend.selection_operations == []


async def test_confirm_selection_rejects_empty(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[]
            )
        assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("indexes", [[0], [3], [1, 1]])
async def test_confirm_selection_rejects_invalid_indexes(
    tmp_path: Path, indexes: list[int]
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=indexes
            )
        assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_confirm_selection_rejects_non_pending_task(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        task = await service.create_torrent(
            user_id=user_id, payload_base64=make_torrent(), selected_file_indexes=None
        )
        follow = service.attempt_broadcast.follow
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=task.task_id, selected_file_indexes=[1]
            )
        assert caught.value.code is ErrorCode.INVALID_STATE


async def test_confirm_selection_unmatched_applies_options_then_rejects_repeat(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        assert result.accepted is True
        assert backend.selection_operations == ["change_option", "unpause"]
        assert backend.change_option_calls == [
            (attempt.gid, {"select-file": "1"})
        ]
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            changed = await repository.get_attempt(attempt.id)
            source = await repository.get_source_for_attempt(attempt.id)
            record = await repository.get_follow_for_task(pending.task_id)
            task = await repository.get_task(user_id=user_id, task_id=pending.task_id)
        assert changed.resource_key.endswith(":selected:1")
        assert source.selected_file_indexes == (1,)
        assert record.state is FollowState.FOLLOWED
        assert record.requires_selection is False
        assert task.reserved_bytes == 3
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        assert caught.value.code is ErrorCode.INVALID_STATE


async def test_confirm_selection_live_match_attaches_and_stops_pending(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        target = await service.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=[1]
        )
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        assert result.outcome is RegistrationOutcome.JOINED_LIVE
        assert result.attempt_id == target.attempt_id
        assert result.task_id != pending.task_id
        assert result.stop_confirmed is True
        assert backend.stop_calls == [attempt.gid]
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(result.task_id)
            old = await repository.get_task(user_id=user_id, task_id=pending.task_id)
        assert record.state is FollowState.FOLLOWED
        assert record.requires_selection is False
        assert old.subscription_status.value == "cancelled"


@pytest.mark.parametrize(
    "stop_error",
    [
        DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "连接失败"),
        DomainError(ErrorCode.INVALID_STATE, "引擎拒绝停止"),
    ],
    ids=["submission_uncertain", "invalid_state"],
)
async def test_confirm_selection_live_match_stop_failure_keeps_committed_result(
    tmp_path: Path, stop_error: DomainError
) -> None:
    """加入分支的事务已提交后引擎停止失败：不得返回与库里相反的错误，
    attempt 留 uncertain 交给 recover_pending 下一轮重发 stop 收敛。"""
    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

    async with recovery_runtime(tmp_path) as (commands, recovery, user_id):
        backend = SelectionBackend()
        commands.backend = backend
        recovery.backend = backend
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        async with commands.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        await commands.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=[1]
        )
        pending, follow, attempt, _payload = await pending_selection(commands, user_id, backend)
        follow.backend = backend
        backend.stop_error = stop_error

        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )

        assert result.accepted is True
        assert result.stop_confirmed is False
        assert backend.stop_calls == [attempt.gid]
        async with commands.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(result.task_id)
            old_task = await repository.get_task(user_id=user_id, task_id=pending.task_id)
            old_attempt = await repository.get_attempt(attempt.id)
        assert record.state is FollowState.FOLLOWED
        assert old_task.subscription_status.value == "cancelled"
        assert old_attempt.submission_state == "uncertain"

        backend.stop_error = None
        await recovery.recover_pending()

        assert backend.stop_calls == [attempt.gid, attempt.gid]
        async with commands.uow_factory() as uow:
            old_attempt = await DownloadRepository(uow.connection).get_attempt(attempt.id)
        assert old_attempt.submission_state == "submitted"


async def test_confirm_selection_completed_first_ownership_charges_content(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        target = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[1]
        )
        await complete_selected_target(service, user_id, target, owned=False)
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        assert result.outcome is RegistrationOutcome.ATTACHED_COMPLETED
        async with service.uow_factory() as uow:
            from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

            quota = await QuotaRepository(uow.connection).get(user_id)
            source = await DownloadRepository(uow.connection).get_source_for_attempt(
                pending.attempt_id
            )
        assert quota.used_bytes == 3
        assert ":pending:" in source.resource_key


async def test_confirm_selection_completed_existing_ownership_does_not_charge_twice(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        target = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[1]
        )
        await complete_selected_target(service, user_id, target, owned=True)
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        assert result.outcome is RegistrationOutcome.DUPLICATE
        async with service.uow_factory() as uow:
            from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

            quota = await QuotaRepository(uow.connection).get(user_id)
        assert quota.used_bytes == 3


async def test_confirm_selection_quota_failure_leaves_pending_unchanged(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from sqlalchemy import update

        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
        from aria2deck.infrastructure.sqlite.schema import quota_accounts, users

        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        await service.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=[1]
        )
        pending, follow, _attempt, _payload = await pending_selection(service, user_id, backend)
        async with service.uow_factory() as uow:
            await uow.connection.execute(
                update(users).where(users.c.id == user_id).values(quota_bytes=4)
            )
            await uow.connection.execute(
                update(quota_accounts)
                .where(quota_accounts.c.user_id == user_id)
                .values(used_bytes=2)
            )
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        assert caught.value.code is ErrorCode.QUOTA_EXCEEDED
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            task = await repository.get_task(user_id=user_id, task_id=pending.task_id)
            record = await repository.get_follow_for_task(pending.task_id)
        assert task.subscription_status.value == "paused"
        assert record.state is FollowState.PENDING_SELECTION


async def test_confirm_selection_change_option_failure_stays_applying(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        backend.change_option_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "offline")
        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        assert caught.value.code is ErrorCode.RPC_UNAVAILABLE
        assert backend.unpause_calls == []
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_follow_for_task(pending.task_id)
            changed = await repository.get_attempt(attempt.id)
        assert record.state is FollowState.APPLYING_SELECTION
        assert changed.resource_key.endswith(":selected:1")


def _late_seeing_factory(unseen: list[int]) -> Callable[..., DownloadRepository]:
    """前两次 live/completed 查询看不到目标：模拟事务外查询与改键事务之间的窗口。"""

    def factory(uow) -> DownloadRepository:
        repository = DownloadRepository(uow.connection)
        live = repository.find_live_attempt
        completed = repository.find_completed_attempt

        async def blind_live(resource_keys):
            if unseen:
                unseen.pop()
                return None
            return await live(resource_keys)

        async def blind_completed(resource_keys):
            if unseen:
                unseen.pop()
                return None
            return await completed(resource_keys)

        repository.find_live_attempt = blind_live  # type: ignore[method-assign]
        repository.find_completed_attempt = blind_completed  # type: ignore[method-assign]
        return repository

    return factory


async def test_confirm_selection_attaches_to_source_holding_target_key_after_cancel(
    tmp_path: Path,
) -> None:
    """同选择集曾创建后被取消：target_key 仍被旧 source 行占着，确认不得撞唯一约束。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        target = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[1]
        )
        assert (await service.cancel(user_id=user_id, task_ids=[target.task_id]))[0].accepted
        async with service.uow_factory() as uow:
            old_attempt = await DownloadRepository(uow.connection).get_attempt(target.attempt_id)
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)

        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )

        assert result.accepted is True and result.task_id == pending.task_id
        assert backend.selection_operations == ["change_option", "unpause"]
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            changed = await repository.get_attempt(attempt.id)
            source = await repository.get_source_for_attempt(attempt.id)
            old = await repository.get_attempt(target.attempt_id)
            record = await repository.get_follow_for_task(pending.task_id)
        assert changed.resource_key == old_attempt.resource_key
        assert changed.source_id == old_attempt.source_id == source.id
        assert changed.error_code is None
        assert source.selected_file_indexes == (1,)
        assert old.status is AttemptStatus.CANCELLED
        assert (old.source_id, old.resource_key) == (old_attempt.source_id, old_attempt.resource_key)
        assert record.state is FollowState.FOLLOWED


async def test_confirm_selection_attaches_to_source_whose_completed_content_is_deleting(
    tmp_path: Path,
) -> None:
    """同选择集曾完成但内容已进删除链：find_completed_attempt 不命中，改键同样会撞。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from sqlalchemy import update

        from aria2deck.domain.content import ContentDeletionState
        from aria2deck.infrastructure.sqlite.schema import content_objects

        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        target = await service.create_torrent(
            user_id=user_id, payload_base64=payload, selected_file_indexes=[1]
        )
        content_id = await complete_selected_target(service, user_id, target, owned=False)
        async with service.uow_factory() as uow:
            await uow.connection.execute(
                update(content_objects)
                .where(content_objects.c.id == content_id)
                .values(deletion_state=ContentDeletionState.PENDING_DELETE)
            )
            old_attempt = await DownloadRepository(uow.connection).get_attempt(target.attempt_id)
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)

        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )

        assert result.accepted is True and result.task_id == pending.task_id
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            changed = await repository.get_attempt(attempt.id)
            source = await repository.get_source_for_attempt(attempt.id)
            old = await repository.get_attempt(target.attempt_id)
            record = await repository.get_follow_for_task(pending.task_id)
        assert changed.source_id == source.id == old_attempt.source_id
        assert changed.resource_key == source.resource_key == old_attempt.resource_key
        assert source.selected_file_indexes == (1,)
        assert old.status is AttemptStatus.COMPLETED and old.completed_content_id == content_id
        assert record.state is FollowState.FOLLOWED


async def test_confirm_selection_rejects_live_attempt_appearing_inside_the_window(
    tmp_path: Path,
) -> None:
    """事务外查询后才出现的同键 live 任务：抛 STALE_EVENT 而非 IntegrityError，重试即加入。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        async with service.uow_factory() as uow:
            other_id = await AccountRepository(uow.connection).create_user(
                username="other", password_hash="cd" * 32, is_admin=False,
                is_initial_password=False, quota_bytes=None, now_ms=1,
            )
        target = await service.create_torrent(
            user_id=other_id, payload_base64=payload, selected_file_indexes=[1]
        )
        pending, follow, attempt, _payload = await pending_selection(service, user_id, backend)
        follow.repository_factory = _late_seeing_factory([2])

        with pytest.raises(DomainError) as caught:
            await follow.confirm_selection(
                user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
            )
        assert caught.value.code is ErrorCode.STALE_EVENT
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            unchanged = await repository.get_attempt(attempt.id)
            record = await repository.get_follow_for_task(pending.task_id)
        assert ":pending:" in unchanged.resource_key and unchanged.error_code == "selection_paused"
        assert record.state is FollowState.PENDING_SELECTION

        result = await follow.confirm_selection(
            user_id=user_id, task_id=pending.task_id, selected_file_indexes=[1]
        )
        assert result.outcome is RegistrationOutcome.JOINED_LIVE
        assert result.attempt_id == target.attempt_id


async def test_inherited_name_excludes_source_http_subscription(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        source = await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("https://example.com/bundle")],
        )
        created = await service.create_torrent(
            user_id=user_id,
            payload_base64=make_torrent([("a.bin", 3)], name="bundle"),
            selected_file_indexes=None,
            inherited_display_name="bundle",
            exclude_task_id=source[0].task_id,
        )
        async with service.uow_factory() as uow:
            task = await DownloadRepository(uow.connection).get_task(
                user_id=user_id, task_id=created.task_id
            )
        assert task.name == "bundle"


async def test_inherited_name_other_content_still_gets_suffix(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        await service.create_torrent(
            user_id=user_id,
            payload_base64=make_torrent([("other.bin", 4)], name="bundle"),
            selected_file_indexes=None,
        )
        source = await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("https://example.com/bundle")],
        )
        created = await service.create_torrent(
            user_id=user_id,
            payload_base64=make_torrent([("new.bin", 3)], name="bundle"),
            selected_file_indexes=None,
            inherited_display_name="bundle",
            exclude_task_id=source[0].task_id,
        )
        async with service.uow_factory() as uow:
            task = await DownloadRepository(uow.connection).get_task(
                user_id=user_id, task_id=created.task_id
            )
        assert task.name == "bundle (2)"


async def test_inherited_name_strict_conflict_is_rejected(tmp_path: Path) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        await service.create_torrent(
            user_id=user_id,
            payload_base64=make_torrent([("other.bin", 4)], name="bundle"),
            selected_file_indexes=None,
        )
        with pytest.raises(DomainError) as caught:
            await service.create_torrent(
                user_id=user_id,
                payload_base64=make_torrent([("new.bin", 3)], name="bundle"),
                selected_file_indexes=None,
                allow_rename=False,
                inherited_display_name="bundle",
            )
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE


@pytest.mark.parametrize(
    "select_files_before_follow, expected_state, requires_selection",
    [
        (True, FollowState.PENDING_SELECTION, True),
        (False, FollowState.FOLLOWED, False),
    ],
)
async def test_plan_uploaded_follows_selection_preference(
    tmp_path: Path,
    select_files_before_follow: bool,
    expected_state: FollowState,
    requires_selection: bool,
) -> None:
    """上传种子走托管跟随：偏好开时建待选择的 BT 任务，关时直接跟随全部文件；follow 没有源 attempt。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        follow = service.attempt_broadcast.follow
        assert follow is not None
        async with service.uow_factory() as uow:
            await DownloadRepository(uow.connection).set_preferences(
                user_id,
                DownloadPreferences(select_files_before_follow=select_files_before_follow),
                1,
            )

        item = await follow.plan_uploaded(
            user_id=user_id,
            payload_base64=make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle"),
        )

        assert item.user_id == user_id
        assert item.follow.source_attempt_id is None
        assert item.follow.state is expected_state
        assert item.follow.requires_selection is requires_selection
        assert item.follow.bt_task_id is not None
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_task(user_id=user_id, task_id=item.follow.bt_task_id)
            attempt = await repository.get_attempt(record.attempt_id)
        assert (attempt.error_code == SELECTION_PAUSED) is requires_selection
        assert backend.submit_calls[-1][0].source.selected_file_indexes is None


async def test_magnet_plan_creates_bt_task(tmp_path: Path) -> None:
    """磁力源任务入库后 plan() 与 HTTP 同路：默认偏好直接跟随，按入库的种子文件建出 BT 任务。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        follow = service.attempt_broadcast.follow
        assert follow is not None
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        content = base64.b64decode(payload)
        storage_path = "objects/magnet-torrent"
        stored = follow.content_store.physical_path(storage_path)
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(content)
        magnet = "magnet:?xt=urn:btih:" + "ab" * 20
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file",
                digest="ab" * 32,
                size=len(content),
                storage_path=storage_path,
                now_ms=1,
            )
            source_id = await repository.create_source(
                kind="magnet",
                resource_key="magnet:key",
                payload_json=payload_json({"uri": magnet}),
                options_json="{}",
                selected_file_indexes_json=None,
                display_name="bundle",
                display_uri=magnet,
                now_ms=1,
            )
            attempt_id = await repository.create_attempt(
                source_id=source_id,
                resource_key="magnet:key",
                gid="magnet-gid",
                total_length=len(content),
                now_ms=1,
            )
            await repository.complete_attempt(attempt_id, content_id=content_id, now_ms=1)
            await repository.create_subscription(
                attempt_id=attempt_id,
                user_id=user_id,
                reserved_bytes=0,
                display_name="bundle",
                display_uri=None,
                now_ms=1,
            )
            attempt = await repository.get_attempt(attempt_id)
            source = await repository.get_source_for_attempt(attempt_id)
        preparation = ContentPreparation(
            ContentIdentity(ContentKind.FILE, "ab" * 32), len(content), storage_path, ()
        )

        plan = await follow.plan(
            attempt=attempt,
            source=source,
            preparation=preparation,
            manifest=(ManifestEntry("bundle.torrent", len(content)),),
        )

        assert len(plan.items) == 1
        item = plan.items[0]
        assert item.user_id == user_id
        assert item.follow.source_attempt_id == attempt_id
        assert item.follow.state is FollowState.FOLLOWED
        assert item.follow.bt_task_id is not None
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_task(user_id=user_id, task_id=item.follow.bt_task_id)
            bt_source = await repository.get_source_for_attempt(record.attempt_id)
        assert bt_source.kind == "torrent"
        assert plan.non_delivering_user_ids == frozenset({user_id})


async def test_magnet_plan_with_selection_off_creates_separate_bt_task(
    tmp_path: Path,
) -> None:
    """磁力元数据下载与 BT 内容任务是两个资源：偏好关时 plan() 另起 bt:v1:<hash>:all 的种子任务，不并入磁力自己。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        follow = service.attempt_broadcast.follow
        assert follow is not None
        payload = make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")
        info_hash = parse_torrent(payload).info_hash
        content = base64.b64decode(payload)
        magnet = (
            "magnet:?xt=urn:btih:"
            + base64.b32encode(bytes.fromhex(info_hash)).decode("ascii")
        )
        created = await service.create_uris(user_id=user_id, items=[UriDownloadInput(magnet)])
        assert created[0].attempt_id is not None
        from sqlalchemy import update

        from aria2deck.infrastructure.sqlite.schema import download_attempts

        storage_path = "objects/magnet-metadata"
        stored = follow.content_store.physical_path(storage_path)
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(content)
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            content_id = await ContentRepository(uow.connection).create_object(
                kind="file",
                digest="ab" * 32,
                size=len(content),
                storage_path=storage_path,
                now_ms=1,
            )
            # 真实 _ingest 在 finalize_completion 之前调 plan()：订阅仍 live，只把内容身份挂到 attempt 上。
            await uow.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == created[0].attempt_id)
                .values(completed_content_id=content_id)
            )
            attempt = await repository.get_attempt(created[0].attempt_id)
            assert attempt.error_code is None, "磁力只下元数据，不带 METADATA_ADMISSION_PAUSED 提交"
            source = await repository.get_source_for_attempt(attempt.id)
        preparation = ContentPreparation(
            ContentIdentity(ContentKind.FILE, "ab" * 32), len(content), storage_path, ()
        )

        plan = await follow.plan(
            attempt=attempt,
            source=source,
            preparation=preparation,
            manifest=(ManifestEntry("bundle.torrent", len(content)),),
        )

        assert len(plan.items) == 1
        bt_task_id = plan.items[0].follow.bt_task_id
        assert bt_task_id is not None and bt_task_id != created[0].task_id
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            record = await repository.get_task(user_id=user_id, task_id=bt_task_id)
            bt_attempt = await repository.get_attempt(record.attempt_id)
            bt_source = await repository.get_source_for_attempt(bt_attempt.id)
            stored_follow = await repository.get_follow(source_attempt_id=attempt.id, user_id=user_id)
        assert bt_source.kind == "torrent"
        assert bt_source.resource_key == f"bt:v1:{info_hash}:all"
        assert bt_source.id != source.id
        assert stored_follow is not None and stored_follow.bt_task_id == bt_task_id
        assert source.resource_key == f"bt:v1:{info_hash}:metadata"


async def test_magnet_registration_pre_creates_attempt_directory(tmp_path: Path) -> None:
    """磁力提交前预建 attempt 目录：aria2 的 bt-save-metadata 不建父目录；种子任务不预建，aria2 写盘时自建。"""
    async with runtime(tmp_path) as (service, user_id, _principal, _backend):
        created = await service.create_uris(
            user_id=user_id,
            items=[UriDownloadInput("magnet:?xt=urn:btih:" + "ab" * 20)],
        )
        assert created[0].attempt_id is not None
        assert (tmp_path / "downloads" / str(created[0].attempt_id)).is_dir()

        torrent = await service.create_torrent(
            user_id=user_id,
            payload_base64=make_torrent([("a.bin", 3)], name="a"),
            selected_file_indexes=None,
        )
        assert torrent.attempt_id is not None
        assert not (tmp_path / "downloads" / str(torrent.attempt_id)).exists()


# --- B4 回归：源 .torrent 未交付的用户重复添加磁力/HTTP 种子，必须转向新建并交 follow.plan， ---
# --- 不能把源 .torrent 挂成已完成文件；保留源种子与普通完成挂接的行为不变。 ---

_REDOWNLOAD_URIS = {
    "magnet": "magnet:?xt=urn:btih:" + "ab" * 20,
    "http": "https://example.com/bundle.torrent",
}


async def _redownload_retainer(service: DownloadCommandService) -> int:
    """创建保留源种子的第二用户：他的引用让源内容在完成后保持 ACTIVE。"""
    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository

    async with service.uow_factory() as uow:
        other_id = await AccountRepository(uow.connection).create_user(
            username="retainer", password_hash="cd" * 32, is_admin=False,
            is_initial_password=False, quota_bytes=None, now_ms=1,
        )
        await DownloadRepository(uow.connection).set_preferences(
            other_id, DownloadPreferences(keep_follow_source_torrent=True), 1
        )
    return other_id


async def _complete_follow_source(
    service: DownloadCommandService, *, attempt_id: int, generation: int
) -> None:
    """把源任务推进到「元数据入库 → 真实 follow.plan → finalize」完成态。

    只跑到 finalize、不执行终态清理：内容仍是 ACTIVE，正好覆盖多用户保留与
    单用户清理窗口两种重复添加触发条件。generation 区分两次入库的内容身份。
    """
    follow = service.attempt_broadcast.follow
    assert follow is not None
    content = base64.b64decode(make_torrent([("a.bin", 3)], name="bundle"))
    digest = f"{generation:02x}" + "ab" * 31
    storage_path = f"objects/redownload-{generation}"
    stored = follow.content_store.physical_path(storage_path)
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(content)
    async with service.uow_factory() as uow:
        repository = DownloadRepository(uow.connection)
        attempt = await repository.get_attempt(attempt_id)
        content_id = await ContentRepository(uow.connection).create_object(
            kind="file", digest=digest, size=len(content), storage_path=storage_path, now_ms=2,
        )
        # 与真实 _ingest 同序：完成意图先于 plan，订阅在 plan 期间仍 live。
        await repository.begin_completion(
            attempt.id, expected_gid=attempt.gid, content_id=content_id, now_ms=2
        )
        source = await repository.get_source_for_attempt(attempt.id)
    preparation = ContentPreparation(
        ContentIdentity(ContentKind.FILE, digest), len(content), storage_path, ()
    )
    plan = await follow.plan(
        attempt=attempt,
        source=source,
        preparation=preparation,
        manifest=(ManifestEntry("bundle.torrent", len(content)),),
    )
    async with service.uow_factory() as uow:
        await DownloadRepository(uow.connection).finalize_completion(
            attempt_id,
            expected_gid=attempt.gid,
            now_ms=2,
            non_delivering_user_ids=plan.non_delivering_user_ids,
        )


@dataclass(frozen=True)
class _RedownloadState:
    source_file_id: int | None
    content_active: bool
    subscription_count: int
    used_bytes: int
    reserved_bytes: int


async def _redownload_state(
    service: DownloadCommandService, *, user_id: int, source_attempt_id: int
) -> _RedownloadState:
    from sqlalchemy import func, select

    from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
    from aria2deck.infrastructure.sqlite.schema import task_subscriptions

    async with service.uow_factory() as uow:
        repository = DownloadRepository(uow.connection)
        contents = ContentRepository(uow.connection)
        attempt = await repository.get_attempt(source_attempt_id)
        assert attempt.completed_content_id is not None
        content = await contents.get_object(attempt.completed_content_id)
        file_id = await contents.find_user_file(
            user_id=user_id, content_id=attempt.completed_content_id
        )
        count = (
            await uow.connection.execute(
                select(func.count())
                .select_from(task_subscriptions)
                .where(task_subscriptions.c.user_id == user_id)
            )
        ).scalar_one()
        quota = await QuotaRepository(uow.connection).get(user_id)
    return _RedownloadState(
        source_file_id=file_id,
        content_active=content.deletion_state.value == "active",
        subscription_count=int(count),
        used_bytes=quota.used_bytes,
        reserved_bytes=quota.reserved_bytes,
    )


async def _redownload_follow(
    service: DownloadCommandService, *, source_attempt_id: int, user_id: int
):
    async with service.uow_factory() as uow:
        return await DownloadRepository(uow.connection).get_follow(
            source_attempt_id=source_attempt_id, user_id=user_id
        )


async def _repeat_and_assert_reroute(
    service: DownloadCommandService,
    backend: FakeSubmissionBackend,
    *,
    user_id: int,
    uri: str,
    source_attempt_id: int,
    first_bt_task_id: int,
) -> None:
    """默认偏好用户重复添加：必须转向新建源任务，再经真实 follow.plan 复用首个 BT 任务。"""
    before = await _redownload_state(
        service, user_id=user_id, source_attempt_id=source_attempt_id
    )
    submits_before = len(backend.submit_calls)
    repeated = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
    assert repeated[0].accepted
    assert repeated[0].outcome is RegistrationOutcome.CREATED, (
        "源文件未交付时重复添加必须新建进入跟随，不能挂接源 .torrent"
    )
    assert repeated[0].attempt_id is not None
    assert repeated[0].attempt_id != source_attempt_id
    after = await _redownload_state(
        service, user_id=user_id, source_attempt_id=source_attempt_id
    )
    assert after.source_file_id is None, "源 .torrent 不得作为新完成文件交付"
    assert after.subscription_count == before.subscription_count + 1, "每次请求只创建一次订阅"
    assert after.used_bytes == before.used_bytes, "转向新建不得按挂接结算已用配额"
    assert len(backend.submit_calls) == submits_before + 1, "首版接受转向后重新获取一次元数据"

    # 新源任务完成后再次进入真实 follow.plan：按全局去重复用首个 BT 任务。
    await _complete_follow_source(
        service, attempt_id=repeated[0].attempt_id, generation=2
    )
    second_follow = await _redownload_follow(
        service, source_attempt_id=repeated[0].attempt_id, user_id=user_id
    )
    assert second_follow is not None
    assert second_follow.state is FollowState.FOLLOWED
    assert second_follow.source_delivered is False
    assert second_follow.bt_task_id == first_bt_task_id


@pytest.mark.parametrize("kind", ["magnet", "http"])
async def test_redownload_follow_shared_source_reroutes_to_follow_plan(
    tmp_path: Path, kind: str
) -> None:
    """多用户共享源：他人保留源文件使内容 ACTIVE，默认偏好用户重复添加仍应得到 BT 跟随任务。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        retainer_id = await _redownload_retainer(service)
        uri = _REDOWNLOAD_URIS[kind]
        created = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        assert created[0].outcome is RegistrationOutcome.CREATED
        joined = await service.create_uris(user_id=retainer_id, items=[UriDownloadInput(uri)])
        assert joined[0].outcome is RegistrationOutcome.JOINED_LIVE
        source_attempt_id = created[0].attempt_id
        assert source_attempt_id is not None
        await _complete_follow_source(service, attempt_id=source_attempt_id, generation=1)

        first_follow = await _redownload_follow(
            service, source_attempt_id=source_attempt_id, user_id=user_id
        )
        assert first_follow is not None
        assert first_follow.source_delivered is False
        assert first_follow.bt_task_id is not None
        before = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        assert before.source_file_id is None, "默认偏好：finalize 未把源文件交付给当前用户"
        assert before.content_active, "保留源种子的用户让内容保持 ACTIVE"
        retainer_state = await _redownload_state(
            service, user_id=retainer_id, source_attempt_id=source_attempt_id
        )
        assert retainer_state.source_file_id is not None

        await _repeat_and_assert_reroute(
            service,
            backend,
            user_id=user_id,
            uri=uri,
            source_attempt_id=source_attempt_id,
            first_bt_task_id=first_follow.bt_task_id,
        )


@pytest.mark.parametrize("kind", ["magnet", "http"])
async def test_redownload_follow_cleanup_window_reroutes_to_follow_plan(
    tmp_path: Path, kind: str
) -> None:
    """单用户清理窗口：finalize 后、终态清理前内容仍 ACTIVE，重复添加同样转入跟随。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        uri = _REDOWNLOAD_URIS[kind]
        created = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        assert created[0].outcome is RegistrationOutcome.CREATED
        source_attempt_id = created[0].attempt_id
        assert source_attempt_id is not None
        await _complete_follow_source(service, attempt_id=source_attempt_id, generation=1)

        first_follow = await _redownload_follow(
            service, source_attempt_id=source_attempt_id, user_id=user_id
        )
        assert first_follow is not None
        assert first_follow.source_delivered is False
        assert first_follow.bt_task_id is not None
        before = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        assert before.source_file_id is None
        assert before.content_active, "终态清理未执行，源内容仍在清理窗口内"

        await _repeat_and_assert_reroute(
            service,
            backend,
            user_id=user_id,
            uri=uri,
            source_attempt_id=source_attempt_id,
            first_bt_task_id=first_follow.bt_task_id,
        )


@pytest.mark.parametrize("kind", ["magnet", "http"])
async def test_redownload_follow_keep_source_still_attaches(
    tmp_path: Path, kind: str
) -> None:
    """保留源种子：重复添加返回已有完成内容；删掉文件后再添加仍挂接，不得误转向新建。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        async with service.uow_factory() as uow:
            await DownloadRepository(uow.connection).set_preferences(
                user_id, DownloadPreferences(keep_follow_source_torrent=True), 1
            )
        uri = _REDOWNLOAD_URIS[kind]
        created = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        source_attempt_id = created[0].attempt_id
        assert source_attempt_id is not None
        await _complete_follow_source(service, attempt_id=source_attempt_id, generation=1)
        first_follow = await _redownload_follow(
            service, source_attempt_id=source_attempt_id, user_id=user_id
        )
        assert first_follow is not None and first_follow.source_delivered is True
        before = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        assert before.source_file_id is not None
        submits_before = len(backend.submit_calls)

        repeated = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        assert repeated[0].outcome is RegistrationOutcome.DUPLICATE
        assert repeated[0].task_id == created[0].task_id
        assert len(backend.submit_calls) == submits_before, "保留源种子：新增下载提交为 0"

        # 源文件已交付过的用户删掉文件后再添加：走原挂接路径，不进入跟随新建。
        async with service.uow_factory() as uow:
            contents = ContentRepository(uow.connection)
            attempt = await DownloadRepository(uow.connection).get_attempt(source_attempt_id)
            assert attempt.completed_content_id is not None
            file_id = await contents.find_user_file(
                user_id=user_id, content_id=attempt.completed_content_id
            )
            assert file_id is not None
            await contents.remove_user_file(user_id=user_id, file_id=file_id)
            from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

            await QuotaRepository(uow.connection).rebuild(user_id)
        reattached = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        assert reattached[0].outcome is RegistrationOutcome.ATTACHED_COMPLETED
        assert len(backend.submit_calls) == submits_before, "挂接已有内容不新增提交"
        after = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        assert after.source_file_id is not None
        assert after.subscription_count == before.subscription_count + 1


class _CountingQuota:
    """记录配额写入口调用次数：验证每个请求只在最终路径结算一次。"""

    def __init__(self, inner, calls: list) -> None:
        self._inner = inner
        self._calls = calls

    async def reserve(self, user_id: int, amount: int):
        self._calls.append(("reserve", user_id, amount))
        return await self._inner.reserve(user_id, amount)

    async def complete_download(
        self, user_id: int, reserved_bytes: int, *, content_size: int, already_owned: bool
    ):
        self._calls.append(
            ("complete_download", user_id, reserved_bytes, content_size, already_owned)
        )
        return await self._inner.complete_download(
            user_id, reserved_bytes,
            content_size=content_size, already_owned=already_owned,
        )


async def test_redownload_follow_quota_and_subscription_settle_once(tmp_path: Path) -> None:
    """转向新建的请求只做一次配额预留、新增一条订阅；完成跟随源后预留全部释放。"""
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        uri = _REDOWNLOAD_URIS["http"]
        declared_size = len(base64.b64decode(make_torrent([("a.bin", 3)], name="bundle")))
        service.preflight.client.sizes[uri] = declared_size
        created = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])
        source_attempt_id = created[0].attempt_id
        assert source_attempt_id is not None
        await _complete_follow_source(service, attempt_id=source_attempt_id, generation=1)
        before = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        bt_reserved = 3  # 首个 BT 内容任务（a.bin 3 字节）仍存活，它的预留不属于本次请求。
        assert (before.used_bytes, before.reserved_bytes) == (0, bt_reserved), (
            "首次完成后源任务已结清，只剩存活 BT 任务的预留"
        )

        calls: list = []
        inner_factory = service.quota_repository_factory

        def counting_factory(uow):
            return _CountingQuota(inner_factory(uow), calls)

        service.quota_repository_factory = counting_factory
        repeated = await service.create_uris(user_id=user_id, items=[UriDownloadInput(uri)])

        assert repeated[0].outcome is RegistrationOutcome.CREATED
        assert calls == [("reserve", user_id, declared_size)], (
            "转向新建只预留一次，不得再按挂接 complete_download 结算"
        )
        after = await _redownload_state(
            service, user_id=user_id, source_attempt_id=source_attempt_id
        )
        assert after.subscription_count == before.subscription_count + 1
        assert (after.used_bytes, after.reserved_bytes) == (0, bt_reserved + declared_size)

        await _complete_follow_source(
            service, attempt_id=repeated[0].attempt_id, generation=2
        )
        settled = await _redownload_state(
            service, user_id=user_id, source_attempt_id=repeated[0].attempt_id
        )
        assert (settled.used_bytes, settled.reserved_bytes) == (0, bt_reserved), (
            "转向源的预留已释放，无预留泄漏"
        )
