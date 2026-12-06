"""读在写前：worker 空闲 tick 不开写事务，候选在开写前被拿走时零副作用。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType

import pytest
from sqlalchemy import event, text

from aria2deck.application.library.deletion import ContentDeletionWorker
from aria2deck.application.packs.dispatcher import PackDispatcher
from aria2deck.domain.content import ContentDeletionState
from aria2deck.domain.packs import PackStatus
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.content import (
    DELETE_LEASE_OWNER,
    DELETE_LEASE_TTL_MS,
    ContentRepository,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .test_library_recovery import _seed_pending_scenario, _state
from .test_library_services import FakeClock, FakeStore, _setup
from .test_pack_admission import create_pack_user, seed_pack_file, setup_pack_world
from .test_pack_dispatcher import RecordingWriter, create_pack, get_job, make_dispatcher

WRITE_PREFIXES = ("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE")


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
    writes = [s for s in statements if s.startswith(WRITE_PREFIXES)]
    assert statements, "预判必须真的查过库"
    assert writes == [], f"空闲 tick 不得开写事务或写库: {writes}"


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


def deletion_worker(database: SQLiteDatabase, clock: FakeClock, store: FakeStore, read_factory=None):
    return ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=read_factory or (lambda: SQLiteReadSession(database)),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )


@pytest.mark.parametrize("worker", ["content-deletion", "pack-dispatcher"])
async def test_idle_tick_opens_no_write_transaction(tmp_path: Path, worker: str) -> None:
    selects: dict[str, int] = {}
    if worker == "content-deletion":
        database, clock = await _setup(tmp_path)
        tick: Callable[[], Awaitable[object]] = deletion_worker(
            database, clock, FakeStore(tmp_path)
        ).step_once
        selects[worker] = 2
    else:
        database, clock, root = await setup_pack_world(tmp_path)
        tick = make_dispatcher(database, clock, DownloadContentStore(root)).step_once
        selects[worker] = 3
    with recorded(database) as statements:
        await tick()
    assert_read_only(statements)
    assert sum(s.startswith("SELECT") for s in statements) == selects[worker]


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

    def read_factory() -> RacingReadSession:
        racing.append(RacingReadSession(database, add_ghost_reference))
        return racing[-1]

    worker = deletion_worker(database, clock, store, read_factory)
    with recorded(database) as statements:
        await worker.step_once()
    assert len(racing) == 1 and racing[0].ran == 1, "竞态钩子必须在预判之后、认领之前跑过"
    assert await _state(database, content_id) is ContentDeletionState.PENDING_DELETE
    assert store.physical_path("objects/file-1").exists(), "新引用出现后不得物理删除"
    # 两个写事务：钩子自己的 INSERT，以及 acquire_or_reclaim（引用复核不过，UPDATE 落空）。
    assert sum(s.startswith("BEGIN") for s in statements) == 2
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
    reads = 0

    def read_factory() -> SQLiteReadSession:
        # 第一个只读会话是忙检（无 packing），第二个才是认领预判：钩子只在认领预判之后触发。
        nonlocal reads
        reads += 1
        if reads == 1:
            return SQLiteReadSession(database)
        racing.append(RacingReadSession(database, cancel_job))
        return racing[-1]

    dispatcher.read_factory = read_factory
    with recorded(database) as statements:
        await dispatcher.step_once()
    assert len(racing) == 1 and racing[0].ran == 1
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED
    assert writer.calls == [], "候选被拿走后不得执行打包"
    # 两个写事务：钩子自己的取消，以及认领（查找落空，认领 UPDATE 不下发）。
    assert sum(s.startswith("BEGIN") for s in statements) == 2
    updates = [s for s in statements if s.startswith("UPDATE")]
    assert len(updates) == 1 and "cancelled" in updates[0]


async def test_dispatcher_claims_due_job_in_exactly_one_write_transaction(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store)

    with recorded(database) as statements:
        assert await dispatcher._claim() == pack_id
    assert sum(s.startswith("BEGIN") for s in statements) == 1
    assert sum(s.startswith("UPDATE") for s in statements) == 1
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING
