from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

import pytest
from sqlalchemy import text

from aria2deck.application.library.commands import LibraryCommandService
from aria2deck.application.packs.cleanup import PackUserCleanup
from aria2deck.application.packs.control import PackControlService
from aria2deck.application.packs.models import PackJobRecord
from aria2deck.application.packs.progress import PackProgressService
from aria2deck.application.packs.source_cleanup import SourceCleanupWorker
from aria2deck.domain.content import ContentDeletionState
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import (
    PackStatus,
    PackStep,
    PreparedOutput,
    SourceCleanupDecision,
)
from aria2deck.domain.quota import Quota
from aria2deck.domain.shares import ShareStatus
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.pack_writer import PackWriterControl
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.pack_fakes import RecordingEvents

from .test_library_services import FakeClock, _digest
from .test_pack_admission import (
    create_pack_user,
    seed_pack_file,
    setup_pack_world,
)
from .test_pack_dispatcher import (
    _packing_job,
    corrupt_quota,
    create_pack,
    get_job,
    make_dispatcher,
)

OWNER_LEASE = ("content-deletion", 300_000)


def make_cleanup_worker(
    database: SQLiteDatabase, clock: FakeClock
) -> SourceCleanupWorker:
    return SourceCleanupWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        clock_ms=clock,
        lease_owner=OWNER_LEASE[0],
        lease_ttl_ms=OWNER_LEASE[1],
    )


def make_control(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    control: PackWriterControl | None = None,
    *,
    lock: asyncio.Lock | None = None,
    events: RecordingEvents | None = None,
) -> PackControlService:
    writer_control = control or PackWriterControl()
    return PackControlService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        stop_writer=writer_control.stop_and_wait,
        clear_writer=writer_control.clear,
        cancel_unsettled=writer_control.cancel_unsettled,
        prepared_store=store,
        clock_ms=clock,
        lease_owner=OWNER_LEASE[0],
        lease_ttl_ms=OWNER_LEASE[1],
        lock=lock or asyncio.Lock(),
        events=events or RecordingEvents(),
    )


async def _run_to_done(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    pack_id: int,
) -> None:
    dispatcher = make_dispatcher(database, clock, store)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    while job.status is PackStatus.PENDING:  # 暂态退避后重试。
        clock.advance(15_000)
        await dispatcher.step_once()
        job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE


async def test_source_cleanup_deletes_via_reference_removal_semantics(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    other = await create_pack_user(database, "other")
    content_id, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5)
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).add_user_file(
            user_id=other, content_id=content_id, display_name="shared", now_ms=1
        )
        await ShareRepository(uow.connection).create_share(
            user_id=user_id, user_file_id=first, code="bye", password_hash=None,
            expires_at_ms=None, max_downloads=None, now_ms=10,
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    store = DownloadContentStore(root)
    pack_id = await create_pack(
        database, clock, store, user_id, [first, second], output_name="mix.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, pack_id)
    job = await get_job(database, pack_id)
    assert job.cleanup_pending is True

    worker = make_cleanup_worker(database, clock)
    outcomes = await worker.step_once()
    assert {(o.decision, o.cleanup_status) for o in outcomes} == {
        (SourceCleanupDecision.DELETE, "deleted"),
        (SourceCleanupDecision.DELETE, "deleted"),
    }
    refreshed = await get_job(database, pack_id)
    assert refreshed.cleanup_pending is False
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        remaining = await content.count_references(content_id)
        state = (await content.get_object(content_id)).deletion_state
        quota = await QuotaRepository(uow.connection).get(user_id)
        sources = await PackRepository(uow.connection).list_sources(pack_id)
        share = await ShareRepository(uow.connection).get_share(1)
        output_size = (await content.get_object(job.output_content_id)).size
    assert remaining == 1  # other 用户仍引用：不误删共享内容。
    assert state is ContentDeletionState.ACTIVE
    assert share.revoked_at_ms is not None
    assert [source.cleanup_status for source in sources] == ["deleted", "deleted"]
    # 本人来源已删：used 只剩输出归档本身，预留清零。
    assert quota == Quota(100 * 1024 * 1024, output_size, 0)


async def test_source_cleanup_identity_matrix(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, matching = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, renamed = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 6)
    _, replaced = await seed_pack_file(database, root, user_id, 3, payload=b"c" * 7)
    _, reused = await seed_pack_file(database, root, user_id, 4, payload=b"d" * 8)
    _, missing = await seed_pack_file(database, root, user_id, 5, payload=b"e" * 9)
    async with SQLiteUnitOfWork(database) as uow:
        replacement_content = await ContentRepository(uow.connection).create_object(
            kind="file", digest=_digest(7), size=4, storage_path="objects/file-7", now_ms=1
        )
    store = DownloadContentStore(root)
    pack_id = await create_pack(
        database, clock, store, user_id,
        [matching, renamed, replaced, reused, missing],
        output_name="matrix.zip", delete_source=True,
    )
    await _run_to_done(database, clock, store, pack_id)

    # 改名：display_name 与快照不一致。
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=renamed, new_name="renamed.bin"
        )
    # 替换：原引用行删除后以同名新内容重建（user_files 身份不可变触发器的真实路径）。
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        await content.remove_user_file(user_id=user_id, file_id=replaced)
        replacement_file = await content.add_user_file(
            user_id=user_id, content_id=replacement_content, display_name="src-3", now_ms=1
        )
    # 复用输出：输出内容对象与来源内容对象同一（安装时按 digest 去重的可达状态）。
    async with SQLiteUnitOfWork(database) as uow:
        source_content = (
            await uow.connection.execute(
                text("SELECT content_id FROM user_files WHERE id = :id"), {"id": reused}
            )
        ).scalar_one()
        await uow.connection.execute(
            text("UPDATE pack_jobs SET output_content_id = :out WHERE id = :pack"),
            {"out": source_content, "pack": pack_id},
        )
    # 已缺失：直接删除引用行。
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).remove_user_file(user_id=user_id, file_id=missing)

    worker = make_cleanup_worker(database, clock)
    outcomes = await worker.step_once()
    assert len(outcomes) == 5
    async with SQLiteUnitOfWork(database) as uow:
        sources = await PackRepository(uow.connection).list_sources(pack_id)
    statuses = {source.snapshot.user_file_id: source for source in sources}
    assert statuses[matching].cleanup_status == "deleted"
    assert statuses[matching].cleanup_error_code is None
    assert statuses[renamed].cleanup_status == "kept"
    assert statuses[replaced].cleanup_status == "deleted"  # 原引用已不在：按已缺失收敛。
    assert statuses[replaced].cleanup_error_code == "already_missing"
    assert statuses[reused].cleanup_status == "kept"  # 输出与来源同内容：保留。
    assert statuses[missing].cleanup_status == "deleted"
    assert statuses[missing].cleanup_error_code == "already_missing"
    assert (await get_job(database, pack_id)).cleanup_pending is False
    async with SQLiteUnitOfWork(database) as uow:
        still_there = await ContentRepository(uow.connection).get_user_file(
            user_id=user_id, file_id=replacement_file
        )
    assert still_there.display_name == "src-3", "替换后的新文件必须保留"


async def test_source_cleanup_busy_conflict_retries_then_converges(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_id, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = DownloadContentStore(root)
    pack_id = await create_pack(
        database, clock, store, user_id, [first], output_name="busy.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, pack_id)
    # 另一个打包任务仍以 pending 来源占用同一内容（模拟进行中的打包）；多带一个来源，
    # 签名才不同，否则 B8 会把它当作已完成输出的挂接而不是新的活动任务。
    _, extra = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5)
    blocker = await create_pack(database, clock, store, user_id, [first, extra], output_name="block.zip")

    worker = make_cleanup_worker(database, clock)
    outcomes = await worker.step_once()
    assert outcomes[0].decision is None
    assert outcomes[0].cleanup_status == "pending"
    assert outcomes[0].error_code == "content_busy"
    assert (await get_job(database, pack_id)).cleanup_pending is True
    assert (await get_job(database, blocker)).status is PackStatus.PENDING

    async with SQLiteUnitOfWork(database) as uow:
        repository = PackRepository(uow.connection)
        for source in await repository.list_sources(blocker):
            await repository.set_source_cleanup(source.id, status="kept")
    outcomes = await worker.step_once()
    assert outcomes[0].decision is SourceCleanupDecision.DELETE
    refreshed = await get_job(database, pack_id)
    assert refreshed.cleanup_pending is False
    async with SQLiteUnitOfWork(database) as uow:
        state = (await ContentRepository(uow.connection).get_object(content_id)).deletion_state
    assert state is ContentDeletionState.PENDING_DELETE  # 最后引用已认领物理删除。


async def test_terminal_delete_sources_do_not_block_each_other(tmp_path: Path) -> None:
    """B8 活锁根因：两个 DONE 的 delete_source 任务引用同一最后引用文件，一轮清理就收敛。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_id, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = DownloadContentStore(root)
    first = await create_pack(
        database, clock, store, user_id, [source], output_name="one.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, first)
    second = await create_pack(
        database, clock, store, user_id, [source], output_name="two.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, second)
    assert (await get_job(database, first)).cleanup_pending is True
    assert (await get_job(database, second)).cleanup_pending is True

    outcomes = await make_cleanup_worker(database, clock).step_once()

    assert [outcome.cleanup_status for outcome in outcomes] == ["deleted", "deleted"]
    for pack_id in (first, second):
        assert (await get_job(database, pack_id)).cleanup_pending is False
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        state = (await content.get_object(content_id)).deletion_state
        references = await content.count_references(content_id)
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert state is ContentDeletionState.PENDING_DELETE, "第一个清理认领物理删除，第二个已缺失"
    assert references == 0
    assert quota == rebuilt


async def test_overlapping_terminal_sources_converge_on_the_intersection(
    tmp_path: Path,
) -> None:
    """两个 DONE 任务只在部分来源上重叠：重叠部分一方删除、另一方已缺失，其余来源照常清理。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_one, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    content_two, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 6)
    content_three, third = await seed_pack_file(database, root, user_id, 3, payload=b"c" * 7)
    store = DownloadContentStore(root)
    left = await create_pack(
        database, clock, store, user_id, [first, second], output_name="left.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, left)
    right = await create_pack(
        database, clock, store, user_id, [second, third], output_name="right.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, right)

    await make_cleanup_worker(database, clock).step_once()

    async with SQLiteUnitOfWork(database) as uow:
        repository = PackRepository(uow.connection)
        left_sources = {s.snapshot.user_file_id: s for s in await repository.list_sources(left)}
        right_sources = {s.snapshot.user_file_id: s for s in await repository.list_sources(right)}
        content = ContentRepository(uow.connection)
        states = {
            content_id: (await content.get_object(content_id)).deletion_state
            for content_id in (content_one, content_two, content_three)
        }
    assert (left_sources[first].cleanup_status, left_sources[first].cleanup_error_code) == ("deleted", None)
    assert (left_sources[second].cleanup_status, left_sources[second].cleanup_error_code) == ("deleted", None)
    assert (right_sources[second].cleanup_status, right_sources[second].cleanup_error_code) == (
        "deleted", "already_missing",
    )
    assert (right_sources[third].cleanup_status, right_sources[third].cleanup_error_code) == ("deleted", None)
    assert set(states.values()) == {ContentDeletionState.PENDING_DELETE}
    assert (await get_job(database, left)).cleanup_pending is False
    assert (await get_job(database, right)).cleanup_pending is False


@pytest.mark.parametrize("blocker_step", ["pending", "packing"])
async def test_packing_blocker_still_protects_the_last_reference(
    tmp_path: Path, blocker_step: str
) -> None:
    """排队或执行中的任务仍是保护者：DONE 任务的来源清理回滚，保护者终态后下一轮收敛。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_id, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = DownloadContentStore(root)
    done = await create_pack(
        database, clock, store, user_id, [source], output_name="done.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, done)
    _, extra = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5)
    blocker = await create_pack(
        database, clock, store, user_id, [source, extra], output_name="live.zip"
    )
    if blocker_step == "packing":
        async with SQLiteUnitOfWork(database) as uow:
            assert await PackRepository(uow.connection).claim_next_pending(now_ms=clock()) == blocker
    worker = make_cleanup_worker(database, clock)

    outcomes = await worker.step_once()

    assert [(o.decision, o.cleanup_status, o.error_code) for o in outcomes] == [
        (None, "pending", "content_busy")
    ]
    assert (await get_job(database, done)).cleanup_pending is True
    async with SQLiteUnitOfWork(database) as uow:
        state = (await ContentRepository(uow.connection).get_object(content_id)).deletion_state
    assert state is ContentDeletionState.ACTIVE, "进行中的打包仍引用来源，不得删除最后引用"

    async with SQLiteUnitOfWork(database) as uow:
        assert await PackRepository(uow.connection).mark_cancelled(blocker, now_ms=clock())
    outcomes = await worker.step_once()

    assert [(o.decision, o.cleanup_status) for o in outcomes] == [
        (SourceCleanupDecision.DELETE, "deleted")
    ]
    assert (await get_job(database, done)).cleanup_pending is False


async def test_manual_delete_in_the_done_window_claims_the_physical_delete(
    tmp_path: Path,
) -> None:
    """DONE 待清理窗口内用户手动删文件：物理删除被认领，随后来源清理以 already_missing 收敛。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_id, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = DownloadContentStore(root)
    done = await create_pack(
        database, clock, store, user_id, [source], output_name="window.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, done)
    commands = LibraryCommandService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        clock_ms=clock,
        lease_owner=OWNER_LEASE[0],
        lease_ttl_ms=OWNER_LEASE[1],
    )

    await commands.delete_user_file(user_id=user_id, file_id=source)  # 修复前抛 CONTENT_BUSY。

    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        state = (await content.get_object(content_id)).deletion_state
        references = await content.count_references(content_id)
    assert state is ContentDeletionState.PENDING_DELETE, "零引用内容必须被认领，不留无人处理的孤儿"
    assert references == 0
    outcomes = await make_cleanup_worker(database, clock).step_once()
    assert [(o.decision, o.cleanup_status) for o in outcomes] == [
        (SourceCleanupDecision.ALREADY_MISSING, "deleted")
    ]
    assert (await get_job(database, done)).cleanup_pending is False


async def test_control_delete_and_clear_record_semantics(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 6)
    _, third = await seed_pack_file(database, root, user_id, 3, payload=b"c" * 7)
    store = DownloadContentStore(root)
    pack_id = await create_pack(
        database, clock, store, user_id, [first], output_name="ctl.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, pack_id)
    job = await get_job(database, pack_id)
    control = make_control(database, clock, store)
    progress = PackProgressService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
    )
    view = await progress.get_pack(user_id, pack_id)
    assert view.status is PackStatus.DONE
    assert view.output is not None and view.output.display_name == "ctl.zip"
    with pytest.raises(DomainError) as caught:  # 来源清理未完成禁止删除。
        await control.delete_pack(user_id, pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE

    await make_cleanup_worker(database, clock).step_once()
    await control.clear_record(user_id, pack_id)  # 清记录：输出引用保留。
    with pytest.raises(DomainError):
        await get_job(database, pack_id)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(
            user_id=user_id, content_id=job.output_content_id
        )
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert output_file is not None
    assert quota.used_bytes > 0

    # 再造一个已完成任务做整体删除：输出引用一并删除。
    pack_two = await create_pack(
        database, clock, store, user_id, [second], output_name="gone.zip", delete_source=False
    )
    await _run_to_done(database, clock, store, pack_two)
    job_two = await get_job(database, pack_two)
    await control.delete_pack(user_id, pack_two)
    with pytest.raises(DomainError):
        await get_job(database, pack_two)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(
            user_id=user_id, content_id=job_two.output_content_id
        )
        state = (await content.get_object(job_two.output_content_id)).deletion_state
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert output_file is None
    assert state is ContentDeletionState.PENDING_DELETE
    # 剩余 used = ctl.zip 输出（清记录保留）+ 未动过的 third 来源；与权威 rebuild 一致。
    assert quota == rebuilt and quota.used_bytes > 0
    with pytest.raises(DomainError) as caught:
        await progress.get_pack(user_id, pack_two)
    assert caught.value.code is ErrorCode.NOT_FOUND
    foreign = await create_pack_user(database, "foreign")
    pack_three = await create_pack(database, clock, store, user_id, [third], output_name="f.zip")
    with pytest.raises(DomainError) as caught:
        await control.delete_pack(foreign, pack_three)
    assert caught.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as caught:  # 活动任务不可删除。
        await control.delete_pack(user_id, pack_three)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert ShareStatus.ACTIVE.value == "active"


async def test_clear_records_removes_only_terminal_with_finished_cleanup(
    tmp_path: Path,
) -> None:
    """A3：清空全部终态打包记录（保留输出）；清理未完成/进行中的记录保留。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    other = await create_pack_user(database, "other")
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 6)
    _, third = await seed_pack_file(database, root, user_id, 3, payload=b"c" * 7)
    _, other_source = await seed_pack_file(database, root, other, 4, payload=b"d" * 5)
    store = DownloadContentStore(root)

    # 1) done + delete_source=True：清理未完成 → 记录保留。
    pending_cleanup = await create_pack(
        database, clock, store, user_id, [first], output_name="wait.zip", delete_source=True
    )
    await _run_to_done(database, clock, store, pending_cleanup)
    # 2) done + delete_source=False：来源标记保留 → 立即可清。
    done = await create_pack(
        database, clock, store, user_id, [second], output_name="done.zip", delete_source=False
    )
    await _run_to_done(database, clock, store, done)
    # 3) 他人终态记录：不受本人清理影响。
    other_done = await create_pack(
        database, clock, store, other, [other_source], output_name="other.zip", delete_source=False
    )
    await _run_to_done(database, clock, store, other_done)
    # 4) 进行中（pending）记录：保留。
    pending = await create_pack(
        database, clock, store, user_id, [third], output_name="live.zip", delete_source=False
    )

    control = make_control(database, clock, store)
    cleared = await control.clear_records(user_id)

    assert cleared == 1
    with pytest.raises(DomainError):
        await get_job(database, done)
    for kept in (pending_cleanup, pending, other_done):
        assert (await get_job(database, kept)).status in {PackStatus.DONE, PackStatus.PENDING}
    # 输出引用保留：done.zip 归档仍在本人文件里（记录删除但输出未动）。
    async with SQLiteUnitOfWork(database) as uow:
        rows = (
            await uow.connection.execute(
                text("SELECT display_name FROM user_files WHERE user_id = :u"),
                {"u": user_id},
            )
        ).fetchall()
    names = {row[0] for row in rows}
    assert "done.zip" in names


async def test_cancel_with_zero_reserved_bytes_skips_release(tmp_path: Path) -> None:
    """零预留任务取消时不调 release，仍然落 CANCELLED 终态。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE pack_jobs SET reserved_bytes = 0 WHERE id = :id"), {"id": pack_id}
        )

    await make_control(database, clock, store).cancel(user_id, pack_id)

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.reserved_bytes == 0


async def test_cancel_with_overdraft_quota_still_marks_cancelled(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl(stop_timeout_seconds=1.0)
    await control.stop_and_wait(pack_id)  # 早到取消：记录黏住到 clear。
    await corrupt_quota(database, user_id)

    await make_control(database, clock, store, control).cancel(user_id, pack_id)  # 不得抛错

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.reserved_bytes == 0
    assert job.physical_reserved_bytes == 0
    assert control.allows_resume(pack_id) is True
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()


async def test_v42_cancel_settles_when_the_quota_reservation_is_under_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """V42：取消时账目 reserved_bytes 低于任务预留，release 抛 INVALID_STATE 仍须落 CANCELLED。"""
    caplog.set_level(logging.WARNING)
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE quota_accounts SET reserved_bytes = 0 WHERE user_id = :id"),
            {"id": user_id},
        )

    await make_control(database, clock, store).cancel(user_id, pack_id)  # 不得抛错

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert "配额账目已损坏" in caplog.text


@pytest.mark.parametrize("entry", ["api", "dispatcher"])
async def test_cancel_rebuilds_a_missing_quota_account(tmp_path: Path, entry: str) -> None:
    """B10：账目行缺失时先按权威口径 rebuild 再释放，API 取消与调度器接管两条入口都收敛。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("DELETE FROM quota_accounts WHERE user_id = :id"), {"id": user_id}
        )
    control = PackWriterControl(stop_timeout_seconds=1.0)

    if entry == "api":
        await make_control(database, clock, store, control).cancel(user_id, pack_id)
    else:
        await control.stop_and_wait(pack_id)  # 取消请求早于 claim。
        await make_dispatcher(database, clock, store, control=control).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert quota == rebuilt == Quota(100 * 1024 * 1024, 10, 0), "账目由 rebuild 重建且无预留"
    assert control.allows_resume(pack_id) is True


@pytest.mark.parametrize("entry", ["cancel", "failure"])
async def test_settlement_rolls_back_when_the_terminal_update_does_not_land(
    tmp_path: Path, entry: str
) -> None:
    """B10：终态 UPDATE 未命中时预留释放随事务回滚，任务保持原状态，不发帧；取消与失败结算同口径。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    if entry == "failure":
        pack_id = await _packing_job(database, clock, store, user_id, first)
    else:
        pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "CREATE TRIGGER test_ignore_terminal BEFORE UPDATE OF status ON pack_jobs "
                "WHEN NEW.status IN ('cancelled', 'failed') BEGIN SELECT RAISE(IGNORE); END"
            )
        )
    control = PackWriterControl(stop_timeout_seconds=1.0)
    events = RecordingEvents()

    with pytest.raises(DomainError) as caught:
        if entry == "failure":
            await make_dispatcher(
                database, clock, store, control=control, events=events
            )._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "来源已变"))
        else:
            await make_control(database, clock, store, control, events=events).cancel(
                user_id, pack_id
            )

    assert caught.value.code is ErrorCode.INVALID_STATE
    job = await get_job(database, pack_id)
    assert job.status is frozen.status and job.reserved_bytes == frozen.reserved_bytes
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes, "预留释放必须随终态一起回滚"
    assert events.frames == []
    if entry == "cancel":
        assert control.allows_resume(pack_id) is False, "取消请求保留待重试"


async def test_stale_cancel_takeover_does_not_touch_a_reused_pack_id(tmp_path: Path) -> None:
    """B10：账户清理清掉控制记录后，同 ID 的新任务不被迟到的调度器结算触碰。"""
    database, clock, root = await setup_pack_world(tmp_path)
    old_user = await create_pack_user(database, "old")
    new_user = await create_pack_user(database, "new")
    _, old_source = await seed_pack_file(database, root, old_user, 1, payload=b"a" * 10)
    _, new_source = await seed_pack_file(database, root, new_user, 2, payload=b"b" * 20)
    store = DownloadContentStore(root)
    control = PackWriterControl(stop_timeout_seconds=1.0)
    lock = asyncio.Lock()
    service = make_control(database, clock, store, control, lock=lock)
    old_id = await create_pack(
        database, clock, store, old_user, [old_source], output_name="old.zip"
    )
    await control.stop_and_wait(old_id)  # 取消请求黏住，结算尚未发生。
    cleanup = PackUserCleanup(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        control=control,
        prepared_store=store,
        clock_ms=clock,
        lock=lock,
    )
    await cleanup.cleanup_user(old_user)

    new_id = await create_pack(
        database, clock, store, new_user, [new_source], output_name="new.zip"
    )
    assert new_id == old_id, "SQLite 复用同一 rowid"
    new_part = root / "packs" / f"prepared-{new_id}.part"
    new_part.parent.mkdir(parents=True, exist_ok=True)
    new_part.write_bytes(b"new part")
    frozen = await get_job(database, new_id)

    await service.settle_stopped(new_id)

    reused = await get_job(database, new_id)
    assert reused.owner_id == new_user
    assert reused.status is PackStatus.PENDING and reused.reserved_bytes == frozen.reserved_bytes
    assert new_part.read_bytes() == b"new part", "不得删除复用 ID 新任务的 part"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(new_user)
    assert quota.reserved_bytes == frozen.reserved_bytes


async def test_cancel_after_completion_clears_stale_writer_state(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl(stop_timeout_seconds=1.0)
    dispatcher = make_dispatcher(database, clock, store, control=control)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    digest = job.output_content_key.split(":", 1)[1]
    canonical = root / "objects" / f"file-{digest}"
    assert canonical.is_file()

    await control.stop_and_wait(pack_id)  # 迟到的取消请求：记录黏住。
    assert control.allows_resume(pack_id) is False

    with pytest.raises(DomainError) as caught:
        await make_control(database, clock, store, control).cancel(user_id, pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert control.allows_resume(pack_id) is True, "终态任务不需要保留控制状态"
    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert canonical.is_file(), "不得删除已完成的输出"


async def test_settle_stopped_missing_job_clears_writer_state(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, old_source = await seed_pack_file(database, root, user_id, 1, payload=b"old" * 4)
    _, new_source = await seed_pack_file(database, root, user_id, 2, payload=b"new" * 5)
    store = DownloadContentStore(root)
    writer_control = PackWriterControl(stop_timeout_seconds=1.0)
    service = make_control(database, clock, store, writer_control)
    dispatcher = make_dispatcher(
        database, clock, store, control=writer_control, settle_cancel=service.settle_stopped
    )
    old_id = await create_pack(
        database, clock, store, user_id, [old_source], output_name="old.zip"
    )
    await dispatcher.step_once()
    assert (await get_job(database, old_id)).status is PackStatus.DONE

    await writer_control.stop_and_wait(old_id)
    async with SQLiteUnitOfWork(database) as uow:
        # 绕过公开删除入口，确定性制造「已停止、未结算、记录缺失」的现场。
        assert await PackRepository(uow.connection).delete_job(old_id)
    settle_error: DomainError | None = None
    try:
        await service.settle_stopped(old_id)
    except DomainError as error:
        settle_error = error

    assert writer_control.allows_resume(old_id) is True, (
        f"old_id={old_id} settle_error={settle_error!r}，记录缺失后仍残留取消控制状态"
    )
    assert settle_error is None

    new_id = await create_pack(
        database, clock, store, user_id, [new_source], output_name="after-missing.zip"
    )
    assert new_id == old_id, "删除最大 rowid 后必须复用编号，才能验证旧状态不污染新任务"
    await dispatcher.step_once()
    new_job = await get_job(database, new_id)
    assert new_job.status is PackStatus.DONE
    assert new_job.owner_id == user_id
    progress = PackProgressService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
    )
    view = await progress.get_pack(user_id, new_id)
    assert view.output is not None and view.output.display_name == "after-missing.zip"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert quota == rebuilt and quota.reserved_bytes == 0, "缺失记录兜底不得重复结算配额"
    print(
        f"C1 missing_job old_id={old_id} new_id={new_id} "
        f"new_status={new_job.status.value} "
        f"old_control_cleared={writer_control.allows_resume(old_id)}"
    )


class PausingStopControl(PackWriterControl):
    """真实停止完成后卡住取消结算，让测试确定性插入并发删除。"""

    def __init__(self) -> None:
        super().__init__(stop_timeout_seconds=1.0)
        self.stopped = asyncio.Event()
        self.resume = asyncio.Event()

    async def stop_and_wait(self, pack_id: int) -> None:
        await super().stop_and_wait(pack_id)
        self.stopped.set()
        await self.resume.wait()


@pytest.mark.parametrize("rowid_case", ["max_rowid", "non_max_rowid"])
async def test_cancel_delete_interleaving(tmp_path: Path, rowid_case: str) -> None:
    started = asyncio.get_running_loop().time()
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, old_source = await seed_pack_file(database, root, user_id, 1, payload=b"old" * 4)
    _, new_source = await seed_pack_file(database, root, user_id, 2, payload=b"new" * 5)
    _, higher_source = await seed_pack_file(database, root, user_id, 3, payload=b"high" * 4)
    store = DownloadContentStore(root)
    writer_control = PausingStopControl()
    service = make_control(database, clock, store, writer_control)
    dispatcher = make_dispatcher(
        database, clock, store, control=writer_control, settle_cancel=service.settle_stopped
    )
    old_id = await create_pack(
        database, clock, store, user_id, [old_source], output_name="old.zip"
    )
    await dispatcher.step_once()
    old_job = await get_job(database, old_id)
    assert old_job.status is PackStatus.DONE
    assert old_job.output_content_id is not None

    higher_id: int | None = None
    if rowid_case == "non_max_rowid":
        higher_id = await create_pack(
            database, clock, store, user_id, [higher_source], output_name="higher.zip"
        )
        await dispatcher.step_once()
        assert higher_id > old_id
        assert (await get_job(database, higher_id)).status is PackStatus.DONE

    cancel_task = asyncio.create_task(service.cancel(user_id, old_id))
    await asyncio.wait_for(writer_control.stopped.wait(), timeout=1.0)
    delete_task = asyncio.create_task(service.clear_record(user_id, old_id))
    try:
        try:
            await asyncio.wait_for(asyncio.shield(delete_task), timeout=2.0)
            deleted_during_stop = True
        except TimeoutError:
            deleted_during_stop = False
    finally:
        writer_control.resume.set()
        cancel_results = await asyncio.gather(cancel_task, return_exceptions=True)
        delete_results = await asyncio.gather(delete_task, return_exceptions=True)
    assert delete_results == [None]
    cancel_error = cancel_results[0]
    async with SQLiteUnitOfWork(database) as uow:
        old_output_file = await ContentRepository(uow.connection).find_user_file(
            user_id=user_id, content_id=old_job.output_content_id
        )
    assert old_output_file is not None, "仅删记录必须保留旧任务输出引用"

    new_id = await create_pack(
        database,
        clock,
        store,
        user_id,
        [new_source],
        output_name=f"new-{rowid_case}.zip",
    )
    if rowid_case == "max_rowid":
        assert new_id == old_id, "删除最大 rowid 后新建任务必须复用旧编号"
    else:
        assert higher_id is not None
        assert new_id > higher_id, "存在更大 rowid 时新任务不得复用旧编号"
    await dispatcher.step_once()
    new_job = await get_job(database, new_id)
    assert new_job.status is PackStatus.DONE, (
        f"rowid_case={rowid_case} old_id={old_id} new_id={new_id} "
        f"new_status={new_job.status.value} "
        f"old_control_cleared={writer_control.allows_resume(old_id)}"
    )
    assert new_job.owner_id == user_id
    progress = PackProgressService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
    )
    view = await progress.get_pack(user_id, new_id)
    assert view.output is not None
    assert view.output.display_name == f"new-{rowid_case}.zip"
    assert writer_control.allows_resume(old_id) is True, (
        f"rowid_case={rowid_case} old_id={old_id} 仍残留旧取消控制状态"
    )
    assert not deleted_during_stop, "删除必须等待取消结算结束"
    assert isinstance(cancel_error, DomainError)
    assert cancel_error.code is ErrorCode.INVALID_STATE
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert quota == rebuilt and quota.reserved_bytes == 0, "交错结算不得重复释放配额"
    print(
        f"C1 {rowid_case} old_id={old_id} higher_id={higher_id} new_id={new_id} "
        f"old_status={old_job.status.value} new_status={new_job.status.value} "
        f"old_control_cleared={writer_control.allows_resume(old_id)} "
        f"delete_during_stop={deleted_during_stop} "
        f"elapsed={asyncio.get_running_loop().time() - started:.3f}s"
    )


class FailingJobRepository(PackRepository):
    async def get_job(self, pack_id: int) -> PackJobRecord:
        raise DomainError(ErrorCode.INVALID_STATE, "读取打包任务失败")


async def test_settle_stopped_propagates_job_lookup_errors(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [source])
    writer_control = PackWriterControl(stop_timeout_seconds=1.0)
    service = PackControlService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: FailingJobRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        stop_writer=writer_control.stop_and_wait,
        clear_writer=writer_control.clear,
        cancel_unsettled=writer_control.cancel_unsettled,
        prepared_store=store,
        clock_ms=clock,
        lease_owner=OWNER_LEASE[0],
        lease_ttl_ms=OWNER_LEASE[1],
        lock=asyncio.Lock(),
        events=RecordingEvents(),
    )
    async with SQLiteUnitOfWork(database) as uow:
        quota_before = await QuotaRepository(uow.connection).get(user_id)
    await writer_control.stop_and_wait(pack_id)

    with pytest.raises(DomainError) as caught:
        await service.settle_stopped(pack_id)

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert writer_control.allows_resume(pack_id) is False, "读取失败必须保留取消现场供重试"
    assert (await get_job(database, pack_id)).status is PackStatus.PENDING
    async with SQLiteUnitOfWork(database) as uow:
        assert await QuotaRepository(uow.connection).get(user_id) == quota_before


class ExplodingQuotaRepository(QuotaRepository):
    """放行码之外的账目异常必须如实上抛，不能被取消流程吞掉。"""

    async def release(self, user_id: int, amount: int) -> Quota:
        raise DomainError(ErrorCode.NOT_FOUND, "用户配额账目不存在")


async def test_cancel_does_not_swallow_unexpected_quota_errors(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl(stop_timeout_seconds=1.0)
    service = PackControlService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=lambda uow: ExplodingQuotaRepository(uow.connection),
        stop_writer=control.stop_and_wait,
        clear_writer=control.clear,
        cancel_unsettled=control.cancel_unsettled,
        prepared_store=store,
        clock_ms=clock,
        lease_owner=OWNER_LEASE[0],
        lease_ttl_ms=OWNER_LEASE[1],
        lock=asyncio.Lock(),
        events=RecordingEvents(),
    )

    with pytest.raises(DomainError) as caught:
        await service.cancel(user_id, pack_id)

    assert caught.value.code is ErrorCode.NOT_FOUND
    assert (await get_job(database, pack_id)).status is PackStatus.PENDING, "事务必须回滚"
    assert control.allows_resume(pack_id) is False, "失败后保留停止记录等待重试"


class FlakyPreparedStore(DownloadContentStore):
    """首次 prepared 清理失败：证明取消可重试，复用 ID 不继承取消。"""

    def __init__(self, root: Path, *, failures: int = 1) -> None:
        super().__init__(root)
        self.failures = failures
        self.removed: list[str] = []

    async def remove_prepared(self, storage_path: str) -> None:
        self.removed.append(storage_path)
        if self.failures:
            self.failures -= 1
            raise OSError("模拟 prepared 清理失败")
        await super().remove_prepared(storage_path)


async def test_cancel_retries_part_removal_and_a_reused_id_starts_clean(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = FlakyPreparedStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"half")
    writer_control = PackWriterControl(stop_timeout_seconds=1.0)
    service = make_control(database, clock, store, writer_control)

    with pytest.raises(OSError):  # 第一次现场清理失败。
        await service.cancel(user_id, pack_id)

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING, "删除失败不得先提交 cancelled"
    assert job.reserved_bytes == frozen.reserved_bytes
    assert job.physical_reserved_bytes == frozen.physical_reserved_bytes
    assert part.exists()
    assert writer_control.allows_resume(pack_id) is False, "取消请求必须保留到清理成功"
    with pytest.raises(DomainError) as caught:  # 未收尾的活动任务不得删记录。
        await service.clear_record(user_id, pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes

    await service.cancel(user_id, pack_id)  # 第二次：清理成功后才结算取消。

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.reserved_bytes == 0 and job.physical_reserved_bytes == 0
    assert not part.exists()
    assert writer_control.allows_resume(pack_id) is True

    await service.clear_record(user_id, pack_id)
    with pytest.raises(DomainError):
        await get_job(database, pack_id)
    reused = await create_pack(database, clock, store, user_id, [first], output_name="again.zip")
    assert reused == pack_id, "SQLite 复用同一 rowid：新任务不得继承旧取消"
    dispatcher = make_dispatcher(database, clock, store, control=writer_control)
    await dispatcher.step_once()
    assert (await get_job(database, reused)).status is PackStatus.DONE


class SettlingPreparedStore(DownloadContentStore):
    """删除 part 期间另一个结算先完成，用来证明取消不会重复结算。"""

    def __init__(self, root: Path, database: SQLiteDatabase, *, user_id: int) -> None:
        super().__init__(root)
        self.database = database
        self.user_id = user_id
        self.pack_id: int | None = None

    async def remove_prepared(self, storage_path: str) -> None:
        await super().remove_prepared(storage_path)
        assert self.pack_id is not None
        async with SQLiteUnitOfWork(self.database) as uow:
            job = await PackRepository(uow.connection).get_job(self.pack_id)
            await QuotaRepository(uow.connection).release(self.user_id, job.reserved_bytes)
            await PackRepository(uow.connection).mark_cancelled(self.pack_id, now_ms=2)


async def test_cancel_does_not_settle_twice_when_the_part_window_closes(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = SettlingPreparedStore(root, database, user_id=user_id)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    store.pack_id = pack_id
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"half")
    writer_control = PackWriterControl(stop_timeout_seconds=1.0)

    with pytest.raises(DomainError) as caught:
        await make_control(database, clock, store, writer_control).cancel(user_id, pack_id)

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert "已结束" in str(caught.value), "不得重复释放预留"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.reserved_bytes == 0 and job.physical_reserved_bytes == 0
    assert not part.exists()
    assert writer_control.allows_resume(pack_id) is True
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


class PausingPreparedStore(DownloadContentStore):
    """第一次 remove_prepared 前暂停，复现旧取消与账户清理/ID 复用的交错。"""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self._paused = False

    async def remove_prepared(self, storage_path: str) -> None:
        if not self._paused:
            self._paused = True
            self.entered.set()
            await self.release.wait()
        await super().remove_prepared(storage_path)


async def _advance_to_prepared_output(
    database: SQLiteDatabase,
    clock: FakeClock,
    root: Path,
    pack_id: int,
    payload: bytes,
) -> tuple[PreparedOutput, Path]:
    prepared = PreparedOutput(
        f"packs/prepared-{pack_id}.part", len(payload), hashlib.sha256(payload).hexdigest()
    )
    part = root / prepared.path
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(payload)
    async with SQLiteUnitOfWork(database) as uow:
        repository = PackRepository(uow.connection)
        assert await repository.claim_next_pending(now_ms=clock()) == pack_id
        for from_step, to_step in (
            (PackStep.VALIDATING, PackStep.COMPRESSING),
            (PackStep.COMPRESSING, PackStep.VERIFYING),
        ):
            assert await repository.update_step(
                pack_id, from_step=from_step, to_step=to_step, now_ms=clock()
            )
        await repository.set_prepared(pack_id, prepared, now_ms=clock())
    return prepared, part


async def test_old_cancel_cannot_delete_a_reused_pack_id_after_account_cleanup(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    old_user = await create_pack_user(database, "old")
    new_user = await create_pack_user(database, "new")
    _, old_source = await seed_pack_file(database, root, old_user, 1, payload=b"old source")
    _, new_source = await seed_pack_file(database, root, new_user, 2, payload=b"new source")
    store = PausingPreparedStore(root)
    writer_control = PackWriterControl(stop_timeout_seconds=1.0)
    old_id = await create_pack(
        database, clock, store, old_user, [old_source], output_name="old.zip"
    )
    old_part = root / "packs" / f"prepared-{old_id}.part"
    old_part.parent.mkdir(parents=True, exist_ok=True)
    old_part.write_bytes(b"old part")
    lifecycle_lock = asyncio.Lock()
    cleanup = PackUserCleanup(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        control=writer_control,
        prepared_store=store,
        clock_ms=clock,
        lock=lifecycle_lock,
    )
    control = make_control(database, clock, store, writer_control, lock=lifecycle_lock)

    cancel_task = asyncio.create_task(control.cancel(old_user, old_id))
    await asyncio.wait_for(store.entered.wait(), timeout=1.0)
    cleanup_task = asyncio.create_task(cleanup.cleanup_user(old_user))
    cleanup_finished_while_cancel_paused = True
    try:
        await asyncio.wait_for(asyncio.shield(cleanup_task), timeout=2.0)
    except TimeoutError:
        cleanup_finished_while_cancel_paused = False

    payload = b"reused prepared output"
    if cleanup_finished_while_cancel_paused:
        # 当前实现：清理已完成并删行，旧取消仍停在删除 part 之前。
        new_id = await create_pack(
            database, clock, store, new_user, [new_source], output_name="new.zip"
        )
        assert new_id == old_id, "SQLite 必须复用同一 pack ID"
        prepared, part = await _advance_to_prepared_output(
            database, clock, root, new_id, payload
        )
        store.release.set()  # 新任务进入 packing+prepared 后才放行旧取消。
        await asyncio.gather(cancel_task, return_exceptions=True)
    else:
        # 共用同一把锁：清理必须等旧取消结束，复用任务只能在此之后出现。
        store.release.set()
        await cancel_task
        await cleanup_task
        new_id = await create_pack(
            database, clock, store, new_user, [new_source], output_name="new.zip"
        )
        assert new_id == old_id, "SQLite 必须复用同一 pack ID"
        prepared, part = await _advance_to_prepared_output(
            database, clock, root, new_id, payload
        )

    reused = await get_job(database, new_id)
    assert reused.owner_id == new_user
    assert reused.status is PackStatus.PACKING
    assert reused.prepared == prepared
    assert part.read_bytes() == payload, "旧取消不得删除复用 ID 新任务的 part"

    with pytest.raises(DomainError) as caught:  # 旧账户的迟到请求只能得到 NOT_FOUND。
        await control.cancel(old_user, new_id)
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert (await get_job(database, new_id)) == reused
    assert part.read_bytes() == payload
    assert not cleanup_finished_while_cancel_paused, "取消与账户清理必须共用同一把锁"


async def _seed_shared_sources(
    database: SQLiteDatabase, root: Path, owner: int, other: int
) -> tuple[int, int, int, int]:
    """两个用户各自拥有同两份内容，且包内路径相同：签名因此一致。"""
    content_one, owner_one = await seed_pack_file(database, root, owner, 1, payload=b"a" * 10)
    content_two, owner_two = await seed_pack_file(database, root, owner, 2, payload=b"b" * 5)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        other_one = await content.add_user_file(
            user_id=other, content_id=content_one, display_name="src-1", now_ms=1
        )
        other_two = await content.add_user_file(
            user_id=other, content_id=content_two, display_name="src-2", now_ms=1
        )
        await QuotaRepository(uow.connection).rebuild(other)
    return owner_one, owner_two, other_one, other_two


async def test_create_attaches_the_real_output_after_the_dispatcher_finishes(
    tmp_path: Path,
) -> None:
    """真实压缩完成后，另一用户提交同签名直接得到 done：没有第二次压缩，产物立即可用。"""
    database, clock, root = await setup_pack_world(tmp_path)
    owner = await create_pack_user(database)
    other = await create_pack_user(database, "other")
    owner_one, owner_two, other_one, other_two = await _seed_shared_sources(
        database, root, owner, other
    )
    store = DownloadContentStore(root)
    first = await create_pack(database, clock, store, owner, [owner_one, owner_two], output_name="mine.zip")
    await _run_to_done(database, clock, store, first)
    archives_before = sorted((root / "objects").glob("file-*"))
    assert len(archives_before) == 3, "两个来源 + 一个归档"
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)

    second = await create_pack(database, clock, store, other, [other_one, other_two], output_name="theirs.zip", delete_source=True)
    job = await get_job(database, second)
    await dispatcher.step_once()

    assert second != first
    assert job.status is PackStatus.DONE
    assert job.output_content_id == (await get_job(database, first)).output_content_id
    assert sorted((root / "objects").glob("file-*")) == archives_before, "挂接不产生新归档"
    assert [frame for frame in events.by_user().get(other, []) if frame["id"] == second] == [], (
        "挂接没有经过调度器，不发帧"
    )
    progress = PackProgressService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
    )
    view = await progress.get_pack(other, second)
    assert (view.status, view.output_name, view.output.display_name if view.output else None) == (
        PackStatus.DONE, "theirs.zip", "theirs.zip",
    )
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(other)
        rebuilt = await QuotaRepository(uow.connection).rebuild(other)
        assert job.output_content_id is not None
        output_size = (await ContentRepository(uow.connection).get_object(job.output_content_id)).size
    assert quota == rebuilt == Quota(100 * 1024 * 1024, 15 + output_size, 0), "自己的来源 15 + 挂接的输出"


async def test_attach_survives_a_restart(tmp_path: Path) -> None:
    """签名持久化在库里：关闭并用新实例重开后，另一用户仍能挂接重启前完成的输出。"""
    database, clock, root = await setup_pack_world(tmp_path)
    owner = await create_pack_user(database)
    other = await create_pack_user(database, "other")
    owner_one, owner_two, other_one, other_two = await _seed_shared_sources(
        database, root, owner, other
    )
    store = DownloadContentStore(root)
    first = await create_pack(database, clock, store, owner, [owner_one, owner_two], output_name="mine.zip")
    await _run_to_done(database, clock, store, first)
    signature = (await get_job(database, first)).signature
    await database.close()

    reopened = SQLiteDatabase(database.path)
    second = await create_pack(reopened, clock, store, other, [other_one, other_two], output_name="theirs.zip")

    job = await get_job(reopened, second)
    assert job.status is PackStatus.DONE
    assert job.signature == signature
    assert job.output_content_id == (await get_job(reopened, first)).output_content_id
    await reopened.close()
