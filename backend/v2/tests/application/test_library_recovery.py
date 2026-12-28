from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from aria2deck.domain.content import ContentDeletionState
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.content import (
    DELETE_LEASE_OWNER,
    DELETE_LEASE_TTL_MS,
    ContentRepository,
)
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .test_library_services import (
    FakeClock,
    FakeStore,
    _create_user,
    _make_services,
    _seed_file,
    _setup,
    _write_store_file,
)


def _worker(database: SQLiteDatabase, clock: FakeClock, store: FakeStore):
    from aria2deck.application.library.deletion import ContentDeletionWorker

    return ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )


async def _sql(database: SQLiteDatabase, statement: str, params: dict[str, object]) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(text(statement), params)


async def _state(database: SQLiteDatabase, content_id: int) -> ContentDeletionState:
    async with SQLiteUnitOfWork(database) as uow:
        return (await ContentRepository(uow.connection).get_object(content_id)).deletion_state


async def _gone(database: SQLiteDatabase, content_id: int) -> bool:
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).get_object(content_id)
    return caught.value.code is ErrorCode.NOT_FOUND


def _physical(store: FakeStore) -> bool:
    return store.physical_path("objects/file-1").exists()


async def _assert_converged(
    database: SQLiteDatabase, store: FakeStore, user_id: int, content_id: int, physical_name: str
) -> None:
    assert await _gone(database, content_id), "对象行必须删除"
    assert not store.physical_path(physical_name).exists(), "物理文件必须删除"
    async with SQLiteUnitOfWork(database) as uow:
        references = (
            await uow.connection.execute(
                text("SELECT COUNT(*) FROM user_files WHERE content_id = :id"),
                {"id": content_id},
            )
        ).scalar_one()
        entries = (
            await uow.connection.execute(
                text("SELECT COUNT(*) FROM content_entries WHERE content_id = :id"),
                {"id": content_id},
            )
        ).scalar_one()
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert references == 0
    assert entries == 0, "条目必须随对象行级联清理，无半成品"
    assert quota.used_bytes == 0


async def _seed_pending_scenario(tmp_path: Path) -> tuple:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1, payload=b"payload")
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-1", b"payload")
    store = FakeStore(root)
    _, commands, _ = _make_services(database, clock, store)
    async with SQLiteUnitOfWork(database) as uow:
        await QuotaRepository(uow.connection).rebuild(user_id)
    return database, clock, store, user_id, content_id, file_id, commands


async def test_backoff_state_is_pruned_to_current_candidates(tmp_path: Path) -> None:
    database, clock, store, _user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=_user_id, file_id=file_id)
    worker = _worker(database, clock, store)
    stale_ids = set(range(10_000, 10_100))
    worker.failure_counts = {content_id: 2, **{item: 3 for item in stale_ids}}
    worker.next_attempt_ms = {
        content_id: clock() + 60_000,
        **{item: clock() + 60_000 for item in stale_ids},
    }

    await worker.step_once()

    assert worker.failure_counts == {content_id: 2}
    assert worker.next_attempt_ms == {content_id: clock() + 60_000}
    assert not stale_ids & worker.failure_counts.keys()
    assert not stale_ids & worker.next_attempt_ms.keys()


async def test_recovery_after_reference_removal_without_lease(tmp_path: Path) -> None:
    """a. 删引用后中断：pending_delete 但租约为空（写入方中断的残留形态）。"""
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    await _sql(
        database,
        "UPDATE content_objects SET delete_lease_owner = NULL, delete_lease_expires_at_ms = NULL "
        "WHERE id = :id",
        {"id": content_id},
    )
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    worker = _worker(database, clock, store)
    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")
    await worker.step_once()  # 无候选，重复执行稳定。


async def test_recovery_after_claim_with_lease_and_reference_recheck(tmp_path: Path) -> None:
    """b. 认领后中断：带租约 pending_delete；新引用出现时安全保留，引用消失后收敛。"""
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    worker = _worker(database, clock, store)

    # 认领后出现新引用（如秒传重建竞态）：worker 必须跳过且不推进状态机。
    await _sql(
        database,
        "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
        "VALUES (:user_id, :content_id, 'ghost', 1)",
        {"user_id": user_id, "content_id": content_id},
    )
    await worker.step_once()
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert _physical(store), "仍有引用的内容不得物理删除"
    await _sql(
        database, "DELETE FROM user_files WHERE content_id = :id", {"id": content_id}
    )

    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")


async def test_recovery_from_tombstone_before_physical_delete(tmp_path: Path) -> None:
    """c. tombstone 后、物理删除前中断：文件仍在盘，重启后收敛。"""
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    async with SQLiteUnitOfWork(database) as uow:
        assert await ContentRepository(uow.connection).write_tombstone(
            content_id, owner=DELETE_LEASE_OWNER, now_ms=clock()
        )
    assert _physical(store)
    assert await _state(database, content_id) is ContentDeletionState.TOMBSTONED

    worker = _worker(database, clock, store)  # 新实例模拟重启
    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")


async def test_recovery_from_missing_file_before_finalize(tmp_path: Path) -> None:
    """d. 物理删除后、删行前中断：幂等收敛。"""
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    async with SQLiteUnitOfWork(database) as uow:
        assert await ContentRepository(uow.connection).write_tombstone(
            content_id, owner=DELETE_LEASE_OWNER, now_ms=clock()
        )
    await store.physical_delete("objects/file-1")
    assert await _state(database, content_id) is ContentDeletionState.TOMBSTONED

    worker = _worker(database, clock, store)
    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")


async def test_recovery_blocked_by_foreign_lease_until_expiry(tmp_path: Path) -> None:
    """e. 租约被他人持有且未过期：跳过；过期后收敛。"""
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    await _sql(
        database,
        "UPDATE content_objects SET delete_lease_owner = 'other-worker', "
        "delete_lease_expires_at_ms = :expiry WHERE id = :id",
        {"expiry": clock() + 600_000, "id": content_id},
    )
    worker = _worker(database, clock, store)
    await worker.step_once()
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert _physical(store), "他人租约未过期时文件必须保留"

    clock.advance(600_001)
    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")


async def test_restart_preserves_download_handoff_deadline(tmp_path: Path) -> None:
    database, clock, store, user_id, content_id, file_id, commands = (
        await _seed_pending_scenario(tmp_path)
    )
    await _sql(
        database,
        "UPDATE content_objects SET next_delete_attempt_at_ms = :deadline WHERE id = :id",
        {"deadline": clock() + 60_000, "id": content_id},
    )
    await commands.delete_user_file(user_id=user_id, file_id=file_id)

    await _worker(database, clock, store).step_once()
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert _physical(store)

    restarted_worker = _worker(database, clock, store)
    await restarted_worker.step_once()
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert _physical(store)

    clock.advance(60_000)
    await restarted_worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")


async def test_download_handoff_defers_reference_deletion_until_expiry(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1, payload=b"payload")
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-1", b"payload")
    store = FakeStore(root)
    _, commands, download = _make_services(database, clock, store)

    target = await download.open_download(user_id=user_id, file_id=file_id)
    assert target.internal_uri == "/_aria2deck_content/objects/file-1"
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    worker = _worker(database, clock, store)
    await worker.step_once()
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert _physical(store)

    clock.advance(60_000)
    await worker.step_once()
    await _assert_converged(database, store, user_id, content_id, "objects/file-1")
