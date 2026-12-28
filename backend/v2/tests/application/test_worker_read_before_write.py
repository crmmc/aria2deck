"""读在写前：worker 空闲 tick 不开写事务，候选在开写前被拿走时零副作用，读会话不与写事务嵌套。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType

import pytest
from sqlalchemy import event, insert, select, text

from aria2deck.application.accounts.models import CleanupReport
from aria2deck.application.accounts.service import AccountService
from aria2deck.application.downloads.preflight import HttpPreflight
from aria2deck.application.downloads.recovery import DownloadRecoveryService, RecoveryReport
from aria2deck.application.library.deletion import ContentDeletionWorker
from aria2deck.application.packs.dispatcher import PackDispatcher
from aria2deck.application.packs.source_cleanup import SourceCleanupWorker
from aria2deck.application.settings.rate_limit import RateLimiter
from aria2deck.domain.content import ContentDeletionState
from aria2deck.domain.packs import PackStatus
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.archive_writer import ArchiveWriter
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.pack_writer import PackWriterControl
from aria2deck.infrastructure.security import CredentialManager
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import (
    DELETE_LEASE_OWNER,
    DELETE_LEASE_TTL_MS,
    ContentRepository,
)
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.schema import content_objects, pack_jobs, users
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.download_fakes import FakePreflightClient, FakeSubmissionBackend, FakeTrackers
from tests.pack_fakes import RecordingEvents

from .test_download_lifecycle import leave_no_tasks, make_lifecycle, runtime
from .test_library_recovery import _seed_pending_scenario, _state
from .test_library_services import (
    FakeClock,
    FakeStore,
    _create_user,
    _make_services,
    _seed_file,
    _setup,
)
from .test_pack_admission import create_pack_user, seed_pack_file, setup_pack_world
from .test_pack_cleanup import make_cleanup_worker
from .test_pack_dispatcher import RecordingWriter, create_pack, get_job, make_dispatcher

WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")


async def _unused_settle_cancel(pack_id: int) -> None:
    """本文件不驱动自取消：结算入口一旦被调用就是测试写错了时序。"""
    raise AssertionError(f"不应触发取消结算 pack_id={pack_id}")


@contextmanager
def recorded(database: SQLiteDatabase) -> Iterator[list[str]]:
    statements: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


def assert_read_only(statements: list[str]) -> None:
    writes = [
        s
        for s in statements
        if s.startswith(WRITE_PREFIXES)
        or (s.startswith("BEGIN") and s != "BEGIN DEFERRED")
    ]
    assert statements, "预判必须真的查过库"
    assert writes == [], f"空闲 tick 不得开写事务或写库: {writes}"


@pytest.mark.parametrize(
    "statement",
    [
        "BEGIN IMMEDIATE",
        "BEGIN EXCLUSIVE",
        "INSERT INTO users DEFAULT VALUES",
        "UPDATE users SET is_admin = 1",
        "DELETE FROM users",
        "REPLACE INTO users DEFAULT VALUES",
    ],
)
def test_read_only_gate_rejects_write_transactions_and_statements(statement: str) -> None:
    with pytest.raises(AssertionError, match="空闲 tick 不得开写事务或写库"):
        assert_read_only(["SELECT 1", statement])


def test_read_only_gate_allows_deferred_transaction_and_rollback() -> None:
    assert_read_only(["BEGIN DEFERRED", "SELECT 1", "ROLLBACK"])


class RacingReadSession(SQLiteReadSession):
    """只读会话归还后立刻执行钩子：模拟「预判看到候选、开写前候选被拿走」。"""

    def __init__(self, database: SQLiteDatabase, after_read: Callable[[], Awaitable[None]]) -> None:
        super().__init__(database)
        self._after_read = after_read
        self.ran = 0

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await super().__aexit__(exception_type, exception, traceback)
        self.ran += 1
        await self._after_read()


def uow_factory(database: SQLiteDatabase) -> Callable[[], SQLiteUnitOfWork]:
    return lambda: SQLiteUnitOfWork(database)


def read_factory(database: SQLiteDatabase) -> Callable[[], SQLiteReadSession]:
    return lambda: SQLiteReadSession(database)


def deletion_worker(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: FakeStore,
    read: Callable[[], SQLiteReadSession] | None = None,
) -> ContentDeletionWorker:
    return ContentDeletionWorker(
        uow_factory=uow_factory(database),
        read_factory=read or read_factory(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )


def cleanup_worker(database: SQLiteDatabase, clock: FakeClock) -> SourceCleanupWorker:
    return make_cleanup_worker(database, clock)


def account_service(database: SQLiteDatabase, clock: FakeClock) -> AccountService:
    return AccountService(
        uow_factory=uow_factory(database),
        read_factory=read_factory(database),
        repository_factory=lambda uow: AccountRepository(uow.connection),
        credentials=CredentialManager(pepper=None, debug=True),
        clock_ms=clock,
        session_ttl_seconds=3600,
        login_account_limiter=RateLimiter(settings=SystemSettings, clock_ms=clock),
    )


def recovery_service(
    database: SQLiteDatabase, clock: FakeClock, backend: FakeSubmissionBackend | None = None
) -> DownloadRecoveryService:
    return DownloadRecoveryService(
        uow_factory=uow_factory(database),
        read_factory=read_factory(database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        backend=backend or FakeSubmissionBackend(),
        trackers=FakeTrackers(),
        clock_ms=clock,
        settings=SystemSettings,
        preflight=HttpPreflight(client=FakePreflightClient()),
    )


async def seed_planned_submission(database: SQLiteDatabase, user_id: int, gid: str) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        downloads = DownloadRepository(uow.connection)
        source_id = await downloads.create_source(
            kind="magnet",
            resource_key=f"magnet:{gid}",
            payload_json='{"uri":"magnet:?xt=urn:btih:' + "ab" * 20 + '"}',
            options_json="{}",
            selected_file_indexes_json=None,
            display_name="race.bin",
            display_uri=None,
            now_ms=1,
        )
        attempt_id = await downloads.create_attempt(
            source_id=source_id, resource_key=f"magnet:{gid}", gid=gid, now_ms=1
        )
        await downloads.create_subscription(
            attempt_id=attempt_id,
            user_id=user_id,
            reserved_bytes=0,
            display_name="race.bin",
            display_uri=None,
            now_ms=1,
        )
    return attempt_id


async def seed_cleanup_pending_job(database: SQLiteDatabase, owner_id: int) -> int:
    """没有来源行的 cleanup_pending 任务：来源清理只会走到 finish 这一步。"""
    async with SQLiteUnitOfWork(database) as uow:
        return int(
            (
                await uow.connection.execute(
                    insert(pack_jobs)
                    .returning(pack_jobs.c.id)
                    .values(
                        owner_id=owner_id,
                        status="cancelled",
                        pack_format="zip",
                        output_name="ghost.zip",
                        source_size=0,
                        reserved_bytes=0,
                        physical_reserved_bytes=0,
                        cleanup_pending=True,
                        created_at_ms=1,
                        updated_at_ms=1,
                    )
                )
            ).scalar_one()
        )


async def cleanup_pending_flag(database: SQLiteDatabase, pack_id: int) -> bool:
    async with SQLiteUnitOfWork(database) as uow:
        return bool(
            (
                await uow.connection.execute(
                    select(pack_jobs.c.cleanup_pending).where(pack_jobs.c.id == pack_id)
                )
            ).scalar_one()
        )


async def content_id_at(database: SQLiteDatabase, storage_path: str) -> int | None:
    """按规范路径定位内容行：行删除后主键可能被复用，不能按 id 断言。"""
    async with SQLiteUnitOfWork(database) as uow:
        return (
            await uow.connection.execute(
                select(content_objects.c.id).where(content_objects.c.storage_path == storage_path)
            )
        ).scalar_one_or_none()


# ---------------------------------------------------------------- 空闲零写


async def polling_round(lifecycle) -> None:
    """驱动 run_polling 恰好一轮：首轮结束后在 sleep 处取消。"""

    async def stop(_delay: float) -> None:
        raise asyncio.CancelledError

    lifecycle.sleep = stop
    with pytest.raises(asyncio.CancelledError):
        await lifecycle.run_polling()


async def test_idle_polling_rounds_are_read_only_and_probe_once_per_minute(tmp_path: Path) -> None:
    async with runtime(tmp_path) as state:
        await leave_no_tasks(state)
        clock = FakeClock(100)
        state.lifecycle = make_lifecycle(state, clock_ms=clock)
        with recorded(state.database) as statements:
            await polling_round(state.lifecycle)
            clock.advance(2_000)
            await polling_round(state.lifecycle)
        assert_read_only(statements)
        assert sum(s.startswith("SELECT") for s in statements) == 2, "每轮恰好一条候选判定语句"
        assert state.backend.version_calls == 1, "首轮探测，2 秒后的第二轮仍在 60 秒内不再探测"


@pytest.mark.parametrize(
    ("worker", "selects"),
    [
        ("content-deletion", 2),
        ("pack-dispatcher", 2),
        ("pack-source-cleanup", 1),
        ("account-deletion", 1),
        ("account-expired-sessions", 1),
        ("download-recovery-pending", 2),
    ],
)
async def test_idle_tick_opens_no_write_transaction(tmp_path: Path, worker: str, selects: int) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    ticks: dict[str, Callable[[], Awaitable[object]]] = {
        "content-deletion": deletion_worker(database, clock, FakeStore(root)).step_once,
        "pack-dispatcher": make_dispatcher(database, clock, DownloadContentStore(root)).step_once,
        "pack-source-cleanup": cleanup_worker(database, clock).step_once,
        "account-deletion": account_service(database, clock).cleanup_pending_users,
        "account-expired-sessions": account_service(database, clock).cleanup_expired_sessions,
        "download-recovery-pending": recovery_service(database, clock).recover_pending,
    }
    with recorded(database) as statements:
        await ticks[worker]()
    assert_read_only(statements)
    assert sum(s.startswith("SELECT") for s in statements) == selects


# ---------------------------------------------------------------- 竞态：预判后候选被拿走


async def test_deletion_skips_candidate_taken_between_peek_and_claim(tmp_path: Path) -> None:
    database, clock, store, user_id, content_id, file_id, commands = await _seed_pending_scenario(
        tmp_path
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE

    async def add_ghost_reference() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                text(
                    "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
                    "VALUES (:user_id, :content_id, 'ghost', 1)"
                ),
                {"user_id": user_id, "content_id": content_id},
            )

    racing: list[RacingReadSession] = []

    def racing_read() -> RacingReadSession:
        racing.append(RacingReadSession(database, add_ghost_reference))
        return racing[-1]

    worker = deletion_worker(database, clock, store, racing_read)
    with recorded(database) as statements:
        await worker.step_once()
    assert len(racing) == 1 and racing[0].ran == 1, "竞态钩子必须在预判之后、认领之前跑过"
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert store.physical_path("objects/file-1").exists(), "新引用出现后不得物理删除"
    # 两个写事务：钩子自己的 INSERT，以及 acquire_or_reclaim（引用复核不过，UPDATE 落空）。
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 2
    updates = [s for s in statements if s.startswith("UPDATE")]
    assert len(updates) == 1 and "delete_lease_owner" in updates[0]


async def test_dispatcher_skips_job_taken_between_peek_and_claim(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = RecordingWriter()
    dispatcher: PackDispatcher = make_dispatcher(database, clock, store, writer=writer)

    async def cancel_job() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                text("UPDATE pack_jobs SET status = 'cancelled' WHERE id = :id"), {"id": pack_id}
            )

    racing: list[RacingReadSession] = []

    def racing_read() -> RacingReadSession:
        # 唯一的只读会话同时查 packing 与到期候选：钩子在它归还后、认领写事务前触发。
        racing.append(RacingReadSession(database, cancel_job))
        return racing[-1]

    dispatcher.read_factory = racing_read
    with recorded(database) as statements:
        await dispatcher.step_once()
    assert len(racing) == 1 and racing[0].ran == 1
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED
    assert writer.calls == [], "候选被拿走后不得执行打包"
    # 两个写事务：钩子自己的取消，以及认领（查找落空，认领 UPDATE 不下发）。
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 2
    updates = [s for s in statements if s.startswith("UPDATE")]
    assert len(updates) == 1 and "cancelled" in updates[0]


async def test_source_cleanup_skips_job_taken_between_peek_and_cleanup(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    pack_id = await seed_cleanup_pending_job(database, user_id)

    async def clear_flag() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                text("UPDATE pack_jobs SET cleanup_pending = 0 WHERE id = :id"), {"id": pack_id}
            )

    racing: list[RacingReadSession] = []

    def racing_read() -> RacingReadSession:
        racing.append(RacingReadSession(database, clear_flag))
        return racing[-1]

    worker = cleanup_worker(database, clock)
    worker.read_factory = racing_read
    with recorded(database) as statements:
        assert await worker.step_once() == []
    assert len(racing) == 1 and racing[0].ran == 1
    assert await cleanup_pending_flag(database, pack_id) is False
    # 三个写事务：钩子、list_sources、count+finish（finish 的条件 UPDATE 落空）。
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 3
    updates = [s for s in statements if s.startswith("UPDATE")]
    assert len(updates) == 2
    assert updates[0] == "UPDATE pack_jobs SET cleanup_pending = 0 WHERE id = ?"  # 钩子
    assert "pack_jobs.cleanup_pending = 1" in updates[1]  # finish_source_cleanup 落空


async def test_account_cleanup_skips_user_taken_between_peek_and_cleanup(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    await _create_user(database, "admin")
    user_id = await _create_user(database, "doomed", admin=False)
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).mark_pending_delete(user_id=user_id, now_ms=1)

    async def hard_delete_elsewhere() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    racing: list[RacingReadSession] = []

    def racing_read() -> RacingReadSession:
        racing.append(RacingReadSession(database, hard_delete_elsewhere))
        return racing[-1]

    service = account_service(database, clock)
    service.read_factory = racing_read
    with recorded(database) as statements:
        report = await service.cleanup_pending_users()
    # 键集分页在本页处理完后再读一页确认结束，钩子随之触发两次。
    assert len(racing) == 2 and all(session.ran == 1 for session in racing)
    assert report == CleanupReport(deleted=0, busy=0, failed=0)
    async with SQLiteUnitOfWork(database) as uow:
        assert (await uow.connection.execute(select(users.c.id).where(users.c.id == user_id))).first() is None
    # 三个写事务：两次钩子的 DELETE 与 hard_delete_user；后者条件不满足，rowcount 为 0。
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 3
    assert sum(s.startswith("DELETE") for s in statements) == 3


async def test_recovery_skips_submission_taken_between_peek_and_submit(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    gid = "00000000000000aa"
    attempt_id = await seed_planned_submission(database, user_id, gid)

    async def submit_elsewhere() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                text("UPDATE download_attempts SET submission_state = 'submitted' WHERE id = :id"),
                {"id": attempt_id},
            )

    racing: list[RacingReadSession] = []

    def racing_read() -> RacingReadSession:
        racing.append(RacingReadSession(database, submit_elsewhere))
        return racing[-1]

    backend = FakeSubmissionBackend()
    recovery = recovery_service(database, clock, backend)
    recovery.read_factory = racing_read
    with recorded(database) as statements:
        report = await recovery.recover_pending()
    assert len(racing) == 1 and racing[0].ran == 1
    assert backend.submit_calls == [], "别处已提交的候选不得重复提交"
    assert backend.confirm_calls == [gid]
    assert report == RecoveryReport(recovered=1, uncertain=0, stopped=0, failed=0)
    async with SQLiteUnitOfWork(database) as uow:
        attempt = await DownloadRepository(uow.connection).get_attempt(attempt_id)
    assert attempt.submission_state == "submitted"
    # 两个写事务：钩子的 UPDATE 与幂等的 mark_submitted；没有 submit_many、mark_uncertain。
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 2
    assert sum(s.startswith("UPDATE") for s in statements) == 2


# ---------------------------------------------------------------- 有待办时恰好一个写事务


async def test_dispatcher_claims_due_job_in_exactly_one_write_transaction(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store)

    with recorded(database) as statements:
        assert await dispatcher._claim() == pack_id
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in statements) == 1
    assert sum(s.startswith("UPDATE") for s in statements) == 1
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


# ---------------------------------------------------------------- 连接池：读会话未归还不得开写


class Guard:
    def __init__(self, name: str) -> None:
        self.name = name
        self.reads = 0
        self.violations: list[str] = []


class GuardedReadSession(SQLiteReadSession):
    def __init__(self, database: SQLiteDatabase, guard: Guard) -> None:
        super().__init__(database)
        self.guard = guard

    async def __aenter__(self) -> GuardedReadSession:
        self.guard.reads += 1
        return await super().__aenter__()

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await super().__aexit__(exception_type, exception, traceback)
        finally:
            self.guard.reads -= 1


def guarded(database: SQLiteDatabase, name: str) -> tuple[Guard, Callable[[], SQLiteUnitOfWork], Callable[[], SQLiteReadSession]]:
    guard = Guard(name)

    def uows() -> SQLiteUnitOfWork:
        if guard.reads:
            guard.violations.append(f"{name}: 读会话未归还就开写事务")
        return SQLiteUnitOfWork(database)

    def reads() -> SQLiteReadSession:
        return GuardedReadSession(database, guard)

    return guard, uows, reads


async def test_workers_never_hold_a_read_session_while_opening_a_write_transaction(
    tmp_path: Path,
) -> None:
    """五类待办同在一个库、连接池只有 2 个连接：并发 tick 必须全部完成且无嵌套持有。"""
    database, clock, root = await setup_pack_world(tmp_path)
    store = DownloadContentStore(root)
    pack_user = await create_pack_user(database, username="packer")
    _, first = await seed_pack_file(database, root, pack_user, 1)
    dispatch_pack_id = await create_pack(database, clock, store, pack_user, [first])
    cleanup_pack_id = await seed_cleanup_pending_job(database, pack_user)
    library_user = await _create_user(database, "librarian", admin=False)
    content_id, file_id = await _seed_file(database, library_user, 2, payload=b"payload")
    _, commands, _ = _make_services(database, clock, FakeStore(root))
    await commands.delete_user_file(user_id=library_user, file_id=file_id)
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    doomed = await _create_user(database, "doomed", admin=False)
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).mark_pending_delete(user_id=doomed, now_ms=1)
    planned_attempt_id = await seed_planned_submission(database, pack_user, "00000000000000bb")

    deletion_guard, deletion_uow, deletion_read = guarded(database, "content-deletion")
    dispatcher_guard, dispatcher_uow, dispatcher_read = guarded(database, "pack-dispatcher")
    cleanup_guard, cleanup_uow, cleanup_read = guarded(database, "pack-source-cleanup")
    account_guard, account_uow, account_read = guarded(database, "account-deletion")
    recovery_guard, recovery_uow, recovery_read = guarded(database, "download-recovery-pending")

    deletion = ContentDeletionWorker(
        uow_factory=deletion_uow,
        read_factory=deletion_read,
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=FakeStore(root),
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    dispatcher = PackDispatcher(
        uow_factory=dispatcher_uow,
        read_factory=dispatcher_read,
        repository_factory=lambda uow: PackRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        writer=ArchiveWriter(),
        content_store=store,
        writer_control=PackWriterControl(),
        settle_cancel=_unused_settle_cancel,
        settings=lambda: SystemSettings(
            pack_format="zip", pack_compression_level=3, min_free_disk=0
        ),
        clock_ms=clock,
        events=RecordingEvents(),
    )
    cleanup = SourceCleanupWorker(
        uow_factory=cleanup_uow,
        read_factory=cleanup_read,
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        clock_ms=clock,
        lease_owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    account = AccountService(
        uow_factory=account_uow,
        read_factory=account_read,
        repository_factory=lambda uow: AccountRepository(uow.connection),
        credentials=CredentialManager(pepper=None, debug=True),
        clock_ms=clock,
        session_ttl_seconds=3600,
        login_account_limiter=RateLimiter(settings=SystemSettings, clock_ms=clock),
    )
    recovery = DownloadRecoveryService(
        uow_factory=recovery_uow,
        read_factory=recovery_read,
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        backend=FakeSubmissionBackend(),
        trackers=FakeTrackers(),
        clock_ms=clock,
        settings=SystemSettings,
        preflight=HttpPreflight(client=FakePreflightClient()),
    )

    results = await asyncio.gather(
        deletion.step_once(),
        dispatcher.step_once(),
        cleanup.step_once(),
        account.cleanup_pending_users(),
        recovery.recover_pending(),
        return_exceptions=True,
    )
    assert [r for r in results if isinstance(r, BaseException)] == []
    for guard in (deletion_guard, dispatcher_guard, cleanup_guard, account_guard, recovery_guard):
        assert guard.reads == 0, f"{guard.name}: 读会话泄漏"
        assert guard.violations == []
    # 每个 worker 都真的做了事：删除收敛、认领并完成打包、来源清理收尾、硬删除、恢复提交。
    assert await content_id_at(database, "objects/file-2") is None
    assert (await get_job(database, dispatch_pack_id)).status is PackStatus.DONE
    assert await cleanup_pending_flag(database, cleanup_pack_id) is False
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await uow.connection.execute(select(users.c.id).where(users.c.id == doomed))
        ).first() is None
        attempt = await DownloadRepository(uow.connection).get_attempt(planned_attempt_id)
    assert attempt.submission_state == "submitted"
