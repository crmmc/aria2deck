from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import event, text

from aria2deck.application.library.commands import LibraryCommandService
from aria2deck.application.library.deletion import ContentDeletionWorker
from aria2deck.application.library.download import LibraryDownloadService
from aria2deck.application.library.models import (
    LINK_MAX_MS,
    LinkRecord,
    RootFileQuery,
    StorageDeleteOutcome,
    UserGuard,
)
from aria2deck.application.library.queries import LibraryQueryService
from aria2deck.domain.content import ContentDeletionState, ContentKind
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import PackSourceSnapshot, PackStatus
from aria2deck.domain.quota import Quota
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import (
    DELETE_LEASE_OWNER,
    DELETE_LEASE_TTL_MS,
    ContentRepository,
)
from aria2deck.infrastructure.sqlite.repositories.download_links import DownloadLinkRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork


def _digest(index: int) -> str:
    return f"{index:064x}"


class FakeClock:
    def __init__(self, now_ms: int = 1_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, milliseconds: int) -> None:
        self.now_ms += milliseconds


@dataclass
class FakeStore:
    root: Path
    deleted: list[str] = field(default_factory=list)
    fail_deletes: bool = False
    deleting: set[str] = field(default_factory=set)

    def mark_deleting(self, storage_path: str) -> None:
        self.deleting.add(storage_path)

    def unmark_deleting(self, storage_path: str) -> None:
        self.deleting.discard(storage_path)

    def is_deleting(self, storage_path: str) -> bool:
        return storage_path in self.deleting

    def physical_path(self, storage_path: str, entry_relative_path: str | None = None) -> Path:
        target = self.root.joinpath(*storage_path.split("/"))
        return target if entry_relative_path is None else target / entry_relative_path

    def on_disk(self, storage_path: str) -> bool:
        return self.root.joinpath(*storage_path.split("/")).exists()

    async def physical_delete(self, storage_path: str) -> None:
        self.deleted.append(storage_path)
        if self.fail_deletes:
            raise OSError("simulated storage failure")
        target = self.root.joinpath(*storage_path.split("/"))
        if target.is_dir():
            import shutil

            shutil.rmtree(target)
        elif target.exists():
            target.unlink()


async def _setup(tmp_path: Path) -> tuple[SQLiteDatabase, FakeClock]:
    database = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(database)
    return database, FakeClock()


async def _create_user(database: SQLiteDatabase, username: str, *, admin: bool = True) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash=_digest(1),
            is_admin=admin,
            quota_bytes=1000,
            now_ms=1,
        )


async def _seed_file(
    database: SQLiteDatabase,
    user_id: int,
    index: int,
    *,
    name: str | None = None,
    payload: bytes | None = None,
) -> tuple[int, int]:
    size = len(payload) if payload is not None else 10
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        content_id = await repository.create_object(
            kind="file", digest=_digest(index), size=size,
            storage_path=f"objects/file-{index}", now_ms=1,
        )
        file_id = await repository.add_user_file(
            user_id=user_id, content_id=content_id, display_name=name or f"file-{index}", now_ms=1
        )
    return content_id, file_id


async def _seed_directory(
    database: SQLiteDatabase,
    user_id: int,
    index: int,
    entries: list[tuple[str, str, str, int]],
) -> tuple[int, int]:
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        content_id = await repository.create_object(
            kind="directory", digest=_digest(index), size=sum(size for *_, size in entries),
            storage_path=f"objects/directory-{index}", now_ms=1,
        )
        for parent, name, entry_kind, size in entries:
            await repository.add_entry(
                content_id=content_id, parent_path=parent, name=name,
                entry_kind=entry_kind, size=size, now_ms=1,
            )
        file_id = await repository.add_user_file(
            user_id=user_id, content_id=content_id, display_name=f"dir-{index}", now_ms=1
        )
    return content_id, file_id


async def _seed_link(
    database: SQLiteDatabase,
    *,
    user_id: int,
    file_id: int,
    issued_at_ms: int,
    last_used_ms: int | None = None,
) -> str:
    """写入一条摘要行，模拟上一个进程签发的临时下载链接。"""
    digest = "ab" * 32
    record = LinkRecord(
        user_id=user_id,
        file_id=file_id,
        path=None,
        credential_generation=1,
        issued_at_ms=issued_at_ms,
        last_used_ms=issued_at_ms if last_used_ms is None else last_used_ms,
        max_expires_at_ms=issued_at_ms + LINK_MAX_MS,
    )
    async with SQLiteUnitOfWork(database) as uow:
        await DownloadLinkRepository(uow.connection).insert_token(digest=digest, record=record)
    return digest


async def _link_last_used(database: SQLiteDatabase, digest: str) -> int | None:
    async with database.connection() as connection:
        row = (
            await connection.execute(
                text("SELECT last_used_ms FROM download_link_tokens WHERE token_digest = :digest"),
                {"digest": digest},
            )
        ).first()
    return None if row is None else int(row[0])


def _make_services(
    database: SQLiteDatabase, clock: FakeClock, store: FakeStore
) -> tuple[LibraryQueryService, LibraryCommandService, LibraryDownloadService]:
    def uow_factory() -> SQLiteUnitOfWork:
        return SQLiteUnitOfWork(database)

    def repository(uow: object) -> ContentRepository:
        return ContentRepository(uow.connection)  # type: ignore[attr-defined]

    def quota_repository(uow: object) -> QuotaRepository:
        return QuotaRepository(uow.connection)  # type: ignore[attr-defined]

    queries = LibraryQueryService(
        uow_factory=uow_factory,
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=repository,
        storage_presence=store,
    )
    commands = LibraryCommandService(
        uow_factory=uow_factory,
        repository_factory=repository,
        quota_repository_factory=quota_repository,
        clock_ms=clock,
        lease_owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    download = LibraryDownloadService(
        uow_factory=uow_factory,
        repository_factory=repository,
        account_repository_factory=lambda uow: AccountRepository(uow.connection),  # type: ignore[attr-defined]
        link_repository_factory=lambda uow: DownloadLinkRepository(uow.connection),  # type: ignore[attr-defined]
        clock_ms=clock,
    )
    return queries, commands, download


async def test_list_root_files_returns_owned_views_and_total(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    other_id = await _create_user(database, "other", admin=False)
    first, _ = await _seed_file(database, user_id, 1)
    second, _ = await _seed_file(database, user_id, 2)
    await _seed_file(database, other_id, 3)
    store = FakeStore(tmp_path / "downloads")
    queries, _, _ = _make_services(database, clock, store)
    page = await queries.list_root_files(user_id=user_id, query=RootFileQuery(1, 10))
    assert page.total == 2
    assert [(view.display_name, view.size) for view in page.items] == [("file-1", 10), ("file-2", 10)]
    assert page.items[0].kind is ContentKind.FILE
    assert first != second
    beyond = await queries.list_root_files(user_id=user_id, query=RootFileQuery(9, 5))
    assert beyond.items == []
    assert beyond.total == 2


async def test_browse_directory_builds_breadcrumbs_and_rejects_non_directories(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    _, file_id = await _seed_file(database, user_id, 1)
    _, dir_file = await _seed_directory(
        database, user_id, 2, [("", "child.bin", "file", 4), ("", "nested", "directory", 0), ("nested", "deep.bin", "file", 3)]
    )
    queries, _, _ = _make_services(database, clock, FakeStore(tmp_path))
    entries, breadcrumbs, total = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10
    )
    nested, nested_breadcrumbs, nested_total = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="nested", page=1, page_size=10
    )
    assert total == 2
    assert [(entry.name, entry.kind) for entry in entries][:1] == [("nested", ContentKind.DIRECTORY)]
    assert [item.path for item in breadcrumbs] == [""]
    assert nested_total == 1
    assert [(item.name, item.path) for item in nested_breadcrumbs] == [
        ("dir-2", ""),
        ("nested", "nested"),
    ]
    with pytest.raises(DomainError) as caught:
        await queries.browse_directory(user_id=user_id, file_id=file_id, path="", page=1, page_size=10)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await queries.browse_directory(
            user_id=user_id, file_id=dir_file, path="child.bin", page=1, page_size=10
        )
    assert caught.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as caught:
        await queries.browse_directory(user_id=user_id, file_id=999, path="", page=1, page_size=10)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_browse_directory_sorts_globally_with_real_modified_time(tmp_path: Path) -> None:
    """F4：排序参数从查询服务传到仓储，时间用真实 modified_at_ms 且 NULL 双向最后。"""
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, dir_file = await _seed_directory(
        database,
        user_id,
        2,
        [("", "a.bin", "file", 1), ("", "b.bin", "file", 3), ("", "c.bin", "file", 2)],
    )
    async with SQLiteUnitOfWork(database) as uow:
        # b 最早、c 居中、a 无时间：名称序 a,b,c 与时间序无关，两种方向 NULL 的 a 都固定在最后。
        for name, modified in [("b.bin", 100), ("c.bin", 200), ("a.bin", None)]:
            await uow.connection.execute(
                text("UPDATE content_entries SET modified_at_ms = :ms WHERE content_id = :cid AND name = :name"),
                {"ms": modified, "cid": content_id, "name": name},
            )
    queries, _, _ = _make_services(database, clock, FakeStore(tmp_path))

    default, _, total = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10
    )
    largest, _, _ = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10,
        sort="size", order="desc",
    )
    newest, _, _ = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10,
        sort="modified_at_ms", order="desc",
    )
    oldest, _, _ = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10,
        sort="modified_at_ms", order="asc",
    )

    assert total == 3
    assert [entry.name for entry in default] == ["a.bin", "b.bin", "c.bin"]
    assert [entry.name for entry in largest] == ["b.bin", "c.bin", "a.bin"]
    assert [entry.name for entry in newest] == ["c.bin", "b.bin", "a.bin"]
    assert [entry.name for entry in oldest] == ["b.bin", "c.bin", "a.bin"]


async def test_search_validates_term_scope_and_isolates_users(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    other_id = await _create_user(database, "other", admin=False)
    await _seed_file(database, user_id, 1, name="Report.pdf")
    _, dir_file = await _seed_directory(
        database, user_id, 2, [("", "docs", "directory", 0), ("docs", "REPORT-q1.txt", "file", 2)]
    )
    await _seed_file(database, other_id, 3, name="other-report")
    queries, _, _ = _make_services(database, clock, FakeStore(tmp_path))
    with pytest.raises(DomainError) as caught:
        await queries.search(user_id=user_id, term="   ", scope_file_id=None)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await queries.search(user_id=user_id, term="x", scope_file_id=999)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    _, plain_file = await _seed_file(database, user_id, 4, name="plain.bin")
    with pytest.raises(DomainError) as caught:
        await queries.search(user_id=user_id, term="x", scope_file_id=plain_file)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert caught.value.args[0] == "搜索范围必须是目录文件"
    hits, truncated = await queries.search(user_id=user_id, term="report", scope_file_id=None)
    assert truncated is False
    assert [(hit.display_name, hit.path) for hit in hits] == [
        ("Report.pdf", ""),
        ("dir-2", "docs/REPORT-q1.txt"),
    ]
    scoped, _ = await queries.search(user_id=user_id, term="report", scope_file_id=dir_file)
    assert [hit.path for hit in scoped] == ["docs/REPORT-q1.txt"]
    foreign, _ = await queries.search(user_id=other_id, term="report", scope_file_id=None)
    assert [hit.display_name for hit in foreign] == ["other-report"]


async def test_storage_listing_and_referencing_users(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    other_id = await _create_user(database, "other", admin=False)
    content_id, _ = await _seed_file(database, user_id, 1)
    orphan_id, _ = await _seed_file(database, user_id, 2)
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).remove_user_file(user_id=user_id, file_id=orphan_id)
    store = FakeStore(tmp_path / "downloads")
    (tmp_path / "downloads" / "objects").mkdir(parents=True)
    (tmp_path / "downloads" / "objects" / "file-1").write_bytes(b"data")
    queries, _, _ = _make_services(database, clock, store)
    views, total = await queries.list_storage_files(page=1, page_size=10)
    assert total == 2
    on_disk_by_id = {view.content_id: view.on_disk for view in views}
    assert on_disk_by_id[content_id] is True
    assert on_disk_by_id[orphan_id] is False
    orphans, orphan_total = await queries.list_storage_files(page=1, page_size=10, orphans_only=True)
    assert orphan_total == 1
    assert orphans[0].content_id == orphan_id
    referencing = await queries.list_referencing_users(content_id)
    assert sorted(row.username for row in referencing) == ["admin"]
    assert await queries.list_referencing_users(orphan_id) == []
    with pytest.raises(DomainError) as caught:
        await queries.list_referencing_users(999)
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert other_id != user_id


async def test_library_pure_queries_do_not_open_write_transactions(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, _ = await _seed_file(database, user_id, 1, name="Report.pdf")
    _, directory_id = await _seed_directory(
        database, user_id, 2, [("", "docs", "directory", 0), ("docs", "report.txt", "file", 3)]
    )
    store = FakeStore(tmp_path / "downloads")
    queries, _, _ = _make_services(database, clock, store)
    statements: list[str] = []
    disk_check_pool_counts: list[int] = []
    original_on_disk = store.on_disk

    def on_disk_outside_connection(storage_path: str) -> bool:
        disk_check_pool_counts.append(database.engine.pool.checkedout())
        return original_on_disk(storage_path)

    store.on_disk = on_disk_outside_connection  # type: ignore[method-assign]

    def capture(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        root = await queries.list_root_files(user_id=user_id, query=RootFileQuery(1, 10))
        entries, _, _ = await queries.browse_directory(
            user_id=user_id, file_id=directory_id, path="docs", page=1, page_size=10
        )
        hits, _ = await queries.search(user_id=user_id, term="report", scope_file_id=directory_id)
        storage, _ = await queries.list_storage_files(page=1, page_size=10)
        referencing = await queries.list_referencing_users(content_id)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert root.total == 2
    assert [entry.name for entry in entries] == ["report.txt"]
    assert [hit.path for hit in hits] == ["docs/report.txt"]
    assert len(storage) == 2
    assert [row.username for row in referencing] == ["admin"]
    assert disk_check_pool_counts == [0, 0]
    assert not any(statement.startswith("BEGIN IMMEDIATE") for statement in statements)


async def test_rename_maps_repository_semantics(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    _, file_id = await _seed_file(database, user_id, 1)
    await _seed_file(database, user_id, 2, name="taken")
    _, commands, _ = _make_services(database, clock, FakeStore(tmp_path))
    view = await commands.rename(user_id=user_id, file_id=file_id, new_name="renamed.bin")
    assert (view.id, view.display_name) == (file_id, "renamed.bin")
    with pytest.raises(DomainError) as caught:
        await commands.rename(user_id=user_id, file_id=file_id, new_name="taken")
    assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
    with pytest.raises(DomainError) as caught:
        await commands.rename(user_id=user_id, file_id=file_id, new_name="a/b")
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await commands.rename(user_id=user_id, file_id=999, new_name="x")
    assert caught.value.code is ErrorCode.NOT_FOUND


async def _seed_pack_source(database: SQLiteDatabase, user_id: int, file_id: int, content_id: int) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        pack_id = await PackRepository(uow.connection).create_job(
            owner_id=user_id, output_name="a.zip", pack_format="zip",
            source_size=10, reserved_bytes=0, physical_reserved_bytes=0,
            delete_source=True, now_ms=1,
        )
        await PackRepository(uow.connection).add_source(
            pack_id,
            PackSourceSnapshot(file_id, content_id, "file:" + _digest(1), "a", 1, 10),
        )


async def _seed_done_pack_job(
    database: SQLiteDatabase, user_id: int, content_id: int, *, output_name: str = "bundle.zip"
) -> int:
    """构造已完成并把打包产物指向指定内容的打包历史。"""
    async with SQLiteUnitOfWork(database) as uow:
        pack_id = await PackRepository(uow.connection).create_job(
            owner_id=user_id, output_name=output_name, pack_format="zip",
            source_size=10, reserved_bytes=0, physical_reserved_bytes=0,
            delete_source=False, now_ms=1,
        )
        await uow.connection.execute(
            text(
                "UPDATE pack_jobs SET status = 'done', step = NULL, step_progress = 100, "
                "output_content_id = :content_id, finished_at_ms = 2 WHERE id = :pack_id"
            ),
            {"content_id": content_id, "pack_id": pack_id},
        )
    return pack_id


async def test_delete_user_file_decision_matrix(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    other_id = await _create_user(database, "other", admin=False)

    # 共享引用：删除一个引用不影响其他用户，也不触发物理删除。
    shared_content, owner_file = await _seed_file(database, user_id, 1)
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).add_user_file(
            user_id=other_id, content_id=shared_content, display_name="shared", now_ms=1
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    store = FakeStore(tmp_path / "downloads")
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=owner_file)
    async with SQLiteUnitOfWork(database) as uow:
        record = await ContentRepository(uow.connection).get_object(shared_content)
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert record.deletion_state is ContentDeletionState.ACTIVE
    assert quota.used_bytes == 0
    assert store.deleted == []

    # 最后引用：认领物理删除并撤销分享。
    last_content, last_file = await _seed_file(database, user_id, 2)
    async with SQLiteUnitOfWork(database) as uow:
        await QuotaRepository(uow.connection).rebuild(user_id)
        await ShareRepository(uow.connection).create_share(
            user_id=user_id, user_file_id=last_file, code="c1", password_hash=None,
            expires_at_ms=None, max_downloads=None, now_ms=10,
        )
    await commands.delete_user_file(user_id=user_id, file_id=last_file)
    async with SQLiteUnitOfWork(database) as uow:
        record = await ContentRepository(uow.connection).get_object(last_content)
        revoked = await ShareRepository(uow.connection).get_share(1)
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert record.deletion_state is ContentDeletionState.PENDING_DELETE
    assert record.delete_lease_owner == DELETE_LEASE_OWNER
    assert revoked.revoked_at_ms is not None
    assert quota.used_bytes == 0

    # 最后引用 + 待清理打包来源：拒绝且不产生任何删除副作用。
    busy_content, busy_file = await _seed_file(database, user_id, 3)
    await _seed_pack_source(database, user_id, busy_file, busy_content)
    async with SQLiteUnitOfWork(database) as uow:
        await QuotaRepository(uow.connection).rebuild(user_id)
    with pytest.raises(DomainError) as caught:
        await commands.delete_user_file(user_id=user_id, file_id=busy_file)
    assert caught.value.code is ErrorCode.CONTENT_BUSY
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        record = await repository.get_object(busy_content)
        assert await repository.count_references(busy_content) == 1
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert record.deletion_state is ContentDeletionState.ACTIVE
    assert quota.used_bytes == 10
    assert store.deleted == []

    with pytest.raises(DomainError) as caught:
        await commands.delete_user_file(user_id=user_id, file_id=999)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_storage_delete_orphans_reports_per_item_outcomes(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    orphan_content, orphan_file = await _seed_file(database, user_id, 1)
    referenced_content, _ = await _seed_file(database, user_id, 2)
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).remove_user_file(user_id=user_id, file_id=orphan_file)
    _, commands, _ = _make_services(database, clock, FakeStore(tmp_path))
    outcomes = await commands.storage_delete_orphans(
        [orphan_content, referenced_content, 999, orphan_content]
    )
    assert outcomes == [
        StorageDeleteOutcome(orphan_content, True),
        StorageDeleteOutcome(referenced_content, False, "content_busy", "内容仍有用户引用"),
        StorageDeleteOutcome(999, False, "not_found", "内容对象不存在"),
        # 重复受理：同批第二次时对象已进入删除流程。
        StorageDeleteOutcome(orphan_content, False, "content_pending_delete", "内容已在删除流程中"),
    ]


def _write_store_file(root: Path, storage_path: str, payload: bytes) -> None:
    target = root.joinpath(*storage_path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


async def test_open_download_resolves_authorization_targets_and_ranges(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    other_id = await _create_user(database, "other", admin=False)
    file_content, file_id = await _seed_file(database, user_id, 1)
    dir_content, dir_file = await _seed_directory(
        database, user_id, 2, [("", "docs", "directory", 0), ("docs", "child.bin", "file", 4)]
    )
    pending_content, pending_file = await _seed_file(database, user_id, 3)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = :id"),
            {"id": pending_content},
        )
    store = FakeStore(tmp_path / "downloads")
    _, _, download = _make_services(database, clock, store)

    target = await download.open_download(user_id=user_id, file_id=file_id)
    assert (target.display_name, target.total_size) == ("file-1", 10)
    assert target.internal_uri == "/_aria2deck_content/objects/file-1"

    for range_header in ("bytes=2-5", "bytes=0-", "items=0-1"):
        ranged = await download.open_download(
            user_id=user_id, file_id=file_id, range_header=range_header
        )
        assert ranged.internal_uri == target.internal_uri

    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id, file_id=file_id, range_header="bytes=99-"
        )
    assert caught.value.code is ErrorCode.RANGE_NOT_SATISFIABLE

    entry_target = await download.open_download(
        user_id=user_id, file_id=dir_file, path="docs/child.bin"
    )
    assert (entry_target.display_name, entry_target.total_size) == ("child.bin", 4)
    assert entry_target.entry_relative_path == "docs/child.bin"
    assert entry_target.internal_uri == "/_aria2deck_content/objects/directory-2/docs/child.bin"

    for kwargs in (
        {"file_id": dir_file},
        {"file_id": file_id, "path": "nested/x"},
        {"file_id": dir_file, "path": "docs"},
        {"file_id": pending_file},
        {"file_id": 999},
    ):
        with pytest.raises(DomainError):
            await download.open_download(user_id=user_id, **kwargs)
    with pytest.raises(DomainError) as caught:
        await download.open_download(user_id=other_id, file_id=file_id)
    assert caught.value.code is ErrorCode.NOT_FOUND

    async with SQLiteUnitOfWork(database) as uow:
        rows = (
            await uow.connection.execute(
                text(
                    "SELECT id, next_delete_attempt_at_ms FROM content_objects "
                    "WHERE id IN (:file_id, :dir_id, :pending_id) ORDER BY id"
                ),
                {"file_id": file_content, "dir_id": dir_content, "pending_id": pending_content},
            )
        ).all()
    assert tuple(rows[0]) == (file_content, clock() + 60_000)
    assert tuple(rows[1]) == (dir_content, clock() + 60_000)
    assert tuple(rows[2]) == (pending_content, None)


async def test_open_download_enforces_user_guard_in_same_transaction(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    async with SQLiteUnitOfWork(database) as uow:
        generation = (
            await AccountRepository(uow.connection).get_user(user_id)
        ).credential_generation
    store = FakeStore(tmp_path / "downloads")
    _, _, download = _make_services(database, clock, store)

    target = await download.open_download(
        user_id=user_id, file_id=file_id, expected_user=UserGuard(user_id, generation)
    )
    assert target.total_size == 10

    # 凭证代数不符（改密后）→ 401，与归属查询同一事务。
    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id, file_id=file_id, expected_user=UserGuard(user_id, generation + 1)
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert str(caught.value) == "链接已失效"

    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE users SET status = 'frozen' WHERE id = :id"), {"id": user_id}
        )
    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id, file_id=file_id, expected_user=UserGuard(user_id, generation)
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED

    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE users SET status = 'active', pending_delete = 1 WHERE id = :id"),
            {"id": user_id},
        )
    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id, file_id=file_id, expected_user=UserGuard(user_id, generation)
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED

    # 不传 expected_user 时行为与现在完全一致：状态拦截交给会话层。
    target = await download.open_download(user_id=user_id, file_id=file_id)
    assert target.internal_uri == "/_aria2deck_content/objects/file-1"


async def test_open_download_slides_persisted_link_usage_in_the_same_transaction(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    store = FakeStore(tmp_path / "downloads")
    _, _, download = _make_services(database, clock, store)
    async with SQLiteUnitOfWork(database) as uow:
        generation = (await AccountRepository(uow.connection).get_user(user_id)).credential_generation
    digest = await _seed_link(
        database, user_id=user_id, file_id=file_id, issued_at_ms=clock.now_ms - 10 * 60 * 1000
    )

    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        target = await download.open_download(
            user_id=user_id,
            file_id=file_id,
            expected_user=UserGuard(user_id, generation, digest, clock.now_ms),
        )
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert target.total_size == 10
    # 准入事务里顺手写回 last_used_ms：不新增独立事务，也不再 SELECT users。
    assert await _link_last_used(database, digest) == clock.now_ms
    assert not [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("SELECT") and "FROM users" in statement
    ]
    assert any("UPDATE download_link_tokens" in statement for statement in statements)


async def test_open_download_rejects_revoked_or_idle_link_records(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    store = FakeStore(tmp_path / "downloads")
    _, _, download = _make_services(database, clock, store)
    async with SQLiteUnitOfWork(database) as uow:
        generation = (await AccountRepository(uow.connection).get_user(user_id)).credential_generation

    # 记录已被撤销（冻结/删除/改密的触发器会删行）：即使内存还认为有效也按失效处理。
    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id,
            file_id=file_id,
            expected_user=UserGuard(user_id, generation, "cd" * 32, clock.now_ms),
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert str(caught.value) == "链接已失效"

    # 记录已静置过期：UPDATE 的条件不满足，同样按失效处理。
    stale = await _seed_link(
        database, user_id=user_id, file_id=file_id, issued_at_ms=clock.now_ms - 2 * LINK_MAX_MS
    )
    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id,
            file_id=file_id,
            expected_user=UserGuard(user_id, generation, stale, clock.now_ms),
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert await _link_last_used(database, stale) == clock.now_ms - 2 * LINK_MAX_MS


async def test_open_download_rejects_existing_token_when_user_is_frozen(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    _, file_id = await _seed_file(database, user_id, 1)
    _, _, download = _make_services(
        database, clock, FakeStore(tmp_path / "downloads")
    )
    async with SQLiteUnitOfWork(database) as uow:
        generation = (
            await AccountRepository(uow.connection).get_user(user_id)
        ).credential_generation
        await uow.connection.execute(
            text("UPDATE users SET status = 'frozen' WHERE id = :user_id"),
            {"user_id": user_id},
        )
    # 先冻结再插入，确保 token 行真实存在，直接验证 UPDATE 内的 users EXISTS。
    digest = await _seed_link(
        database, user_id=user_id, file_id=file_id, issued_at_ms=clock.now_ms
    )

    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id,
            file_id=file_id,
            expected_user=UserGuard(user_id, generation, digest, clock.now_ms),
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert await _link_last_used(database, digest) == clock.now_ms


async def test_open_download_keeps_404_when_guard_user_is_hard_deleted(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    _, file_id = await _seed_file(database, user_id, 1)
    _, _, download = _make_services(
        database, clock, FakeStore(tmp_path / "downloads")
    )
    async with SQLiteUnitOfWork(database) as uow:
        generation = (
            await AccountRepository(uow.connection).get_user(user_id)
        ).credential_generation
    digest = await _seed_link(
        database, user_id=user_id, file_id=file_id, issued_at_ms=clock.now_ms
    )
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("DELETE FROM user_files WHERE user_id = :user_id"), {"user_id": user_id}
        )
        await uow.connection.execute(
            text("DELETE FROM users WHERE id = :user_id"), {"user_id": user_id}
        )

    with pytest.raises(DomainError) as caught:
        await download.open_download(
            user_id=user_id,
            file_id=file_id,
            expected_user=UserGuard(user_id, generation, digest, clock.now_ms),
        )
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert str(caught.value) == "用户不存在"


async def test_deletion_worker_executes_full_chain_from_pending(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-1", b"payload")
    store = FakeStore(root)
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    await worker.step_once()
    assert store.deleted == ["objects/file-1"]
    assert not (root / "objects" / "file-1").exists()
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).get_object(content_id)
    assert caught.value.code is ErrorCode.NOT_FOUND
    await worker.step_once()  # 收敛后无候选，重复执行无副作用。


async def test_deletion_worker_resumes_tombstoned_and_skips_handoff(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    tombstoned_content, tombstoned_file = await _seed_file(database, user_id, 1)
    handoff_content, handoff_file = await _seed_file(database, user_id, 2)
    referenced_content, referenced_file = await _seed_file(database, user_id, 3)
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-1", b"gone")
    _write_store_file(root, "objects/file-2", b"busy")
    _write_store_file(root, "objects/file-3", b"kept")
    store = FakeStore(root)
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=tombstoned_file)
    await commands.delete_user_file(user_id=user_id, file_id=handoff_file)
    await commands.delete_user_file(user_id=user_id, file_id=referenced_file)
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        await repository.write_tombstone(
            tombstoned_content, owner=DELETE_LEASE_OWNER, now_ms=clock()
        )
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET next_delete_attempt_at_ms = :deadline "
                "WHERE id = :id"
            ),
            {"deadline": clock() + 60_000, "id": handoff_content},
        )
        await uow.connection.execute(
            text(
                "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
                "VALUES (:user_id, :content_id, 'ghost', 1)"
            ),
            {"user_id": user_id, "content_id": referenced_content},
        )
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    await worker.step_once()
    assert store.deleted == ["objects/file-1"]
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        assert (await repository.get_object(handoff_content)).deletion_state is ContentDeletionState.PENDING_DELETE
        assert (await repository.get_object(referenced_content)).deletion_state is ContentDeletionState.PENDING_DELETE
    assert (root / "objects" / "file-2").exists()
    assert (root / "objects" / "file-3").exists()


async def test_deletion_worker_backoff_sequence_and_reset(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    store = FakeStore(tmp_path / "downloads")
    store.fail_deletes = True
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
        backoff_seconds=(1, 5, 30, 120, 600),
    )

    expected_backoff = [1, 5, 30, 120, 600, 600]
    for index, backoff in enumerate(expected_backoff):
        await worker.step_once()
        assert len(store.deleted) == index + 1
        assert worker.failure_counts[content_id] == index + 1
        assert worker.next_attempt_ms[content_id] == clock() + backoff * 1000
        await worker.step_once()  # 退避期内跳过。
        assert len(store.deleted) == index + 1
        clock.advance(backoff * 1000)

    store.fail_deletes = False
    clock.advance(600 * 1000)
    await worker.step_once()
    assert store.deleted[-1] == "objects/file-1"
    assert content_id not in worker.failure_counts
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError):
            await ContentRepository(uow.connection).get_object(content_id)


async def test_deletion_worker_finalizes_pack_output_and_marks_history(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    payload = b"archive-bytes"
    content_id, file_id = await _seed_file(database, user_id, 2, name="bundle.zip", payload=payload)
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-2", payload)
    store = FakeStore(root)
    pack_id = await _seed_done_pack_job(database, user_id, content_id)
    async with SQLiteUnitOfWork(database) as uow:
        await QuotaRepository(uow.connection).rebuild(user_id)
        assert await QuotaRepository(uow.connection).get(user_id) == Quota(1000, len(payload), 0)
    _, commands, _ = _make_services(database, clock, store)

    def make_worker() -> ContentDeletionWorker:
        return ContentDeletionWorker(
            uow_factory=lambda: SQLiteUnitOfWork(database),
            read_factory=lambda: SQLiteReadSession(database),
            repository_factory=lambda uow: ContentRepository(uow.connection),
            content_store=store,
            clock_ms=clock,
            owner=DELETE_LEASE_OWNER,
            lease_ttl_ms=DELETE_LEASE_TTL_MS,
        )

    worker = make_worker()
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    await worker.step_once()

    assert store.deleted == ["objects/file-2"]
    assert not (root / "objects" / "file-2").exists()
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        with pytest.raises(DomainError) as caught:
            await repository.get_object(content_id)
        job = await PackRepository(uow.connection).get_job(pack_id)
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
        candidates = await repository.list_deletion_candidates(
            owner=DELETE_LEASE_OWNER, now_ms=clock()
        )
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert job.status is PackStatus.FAILED
    assert job.error_code == "pack_output_deleted"
    assert job.output_content_id is None
    assert job.output_name == "bundle.zip"
    assert job.finished_at_ms == 2
    assert quota == rebuilt == Quota(1000, 0, 0)
    assert candidates == []
    assert worker.failure_counts == {}

    fresh = make_worker()
    await fresh.step_once()
    assert store.deleted == ["objects/file-2"]
    assert fresh.failure_counts == {}


async def test_deletion_worker_skips_when_lease_owned_elsewhere(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    store = FakeStore(tmp_path / "downloads")
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    clock.advance(DELETE_LEASE_TTL_MS + 1)  # 本方租约到期，他方才可抢占。
    async with SQLiteUnitOfWork(database) as uow:
        assert await ContentRepository(uow.connection).acquire_or_reclaim(
            content_id, now_ms=clock(), lease_owner="other-worker", lease_ttl_ms=600_000
        )
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    await worker.step_once()
    assert store.deleted == []
    assert worker.failure_counts == {}


async def test_deletion_worker_loop_stops_on_cancel(tmp_path: Path) -> None:
    database, clock = await _setup(tmp_path)
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=FakeStore(tmp_path),
        clock_ms=clock,
    )

    def immediate_cancel(seconds: float) -> object:
        raise asyncio.CancelledError

    worker.sleep = immediate_cancel  # type: ignore[assignment]
    with pytest.raises(asyncio.CancelledError):
        await worker.run_worker()


async def test_delete_user_file_tolerates_unclaimable_content(tmp_path: Path) -> None:
    # 崩溃残留：内容已进入 pending_delete 但引用行仍在（写入方被中断）。
    # 删除流程仍应完成引用清理，认领失败只记录日志、不向用户报错。
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = :id"),
            {"id": content_id},
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    _, commands, _ = _make_services(database, clock, FakeStore(tmp_path))
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        record = await repository.get_object(content_id)
        assert await repository.count_references(content_id) == 0
        assert await QuotaRepository(uow.connection).get(user_id) == Quota(1000, 0, 0)
    assert record.deletion_state is ContentDeletionState.PENDING_DELETE


async def test_delete_user_file_succeeds_while_account_still_overdraft(tmp_path: Path) -> None:
    """删一个文件后仍超额：删除照常生效，账目按剩余文件量更新，事务不回滚。"""
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    await _seed_file(database, user_id, 1, payload=b"x" * 20)
    _, small_file = await _seed_file(database, user_id, 2, payload=b"y" * 5)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE users SET quota_bytes = 10 WHERE id = :id"), {"id": user_id}
        )
        await uow.connection.execute(
            text("UPDATE quota_accounts SET used_bytes = 25 WHERE user_id = :id"), {"id": user_id}
        )
    _, commands, _ = _make_services(database, clock, FakeStore(tmp_path))

    await commands.delete_user_file(user_id=user_id, file_id=small_file)

    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).get_user_file(user_id=user_id, file_id=small_file)
        assert caught.value.code is ErrorCode.NOT_FOUND
        assert await QuotaRepository(uow.connection).get(user_id) == Quota(10, 20, 0)


async def test_deletion_worker_skips_when_reference_reappears_between_steps(
    tmp_path: Path,
) -> None:
    # list 与 process 之间存在真实竞态窗口：新引用出现时 acquire 拒绝，安全跳过。
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1)
    store = FakeStore(tmp_path / "downloads")
    _, commands, _ = _make_services(database, clock, store)
    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    async with SQLiteUnitOfWork(database) as uow:
        candidates = await ContentRepository(uow.connection).list_deletion_candidates(
            owner=DELETE_LEASE_OWNER, now_ms=clock()
        )
        await uow.connection.execute(
            text(
                "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
                "VALUES (:user_id, :content_id, 'ghost', 1)"
            ),
            {"user_id": user_id, "content_id": content_id},
        )
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    await worker._process(candidates[0])
    assert store.deleted == []
    async with SQLiteUnitOfWork(database) as uow:
        record = await ContentRepository(uow.connection).get_object(content_id)
    assert record.deletion_state is ContentDeletionState.PENDING_DELETE


async def test_browse_empty_directory_returns_no_items_with_real_total(
    tmp_path: Path,
) -> None:
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    _, dir_file = await _seed_directory(database, user_id, 1, [])
    queries, _, _ = _make_services(database, clock, FakeStore(tmp_path))
    entries, breadcrumbs, total = await queries.browse_directory(
        user_id=user_id, file_id=dir_file, path="", page=1, page_size=10
    )
    assert entries == []
    assert total == 0
    assert [(crumb.name, crumb.path) for crumb in breadcrumbs] == [("dir-1", "")]


async def test_content_key_is_released_after_finalize(tmp_path: Path) -> None:
    """删除收敛后同内容可秒传重建：同 digest/kind 再次入库得到全新 content_id。"""
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    content_id, file_id = await _seed_file(database, user_id, 1, payload=b"again")
    root = tmp_path / "downloads"
    _write_store_file(root, "objects/file-1", b"again")
    store = FakeStore(root)
    _, commands, _ = _make_services(database, clock, store)
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        with pytest.raises(DomainError) as caught:  # 删除前：同 content_key 仍被占用。
            await repository.create_object(
                kind="file", digest=_digest(1), size=5, storage_path="objects/dupe", now_ms=2
            )
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE

    await commands.delete_user_file(user_id=user_id, file_id=file_id)
    worker = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )
    await worker.step_once()
    assert store.deleted == ["objects/file-1"]

    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        recreated = await repository.create_object(
            kind="file", digest=_digest(1), size=5, storage_path="objects/file-1", now_ms=3
        )
        new_file = await repository.add_user_file(
            user_id=user_id, content_id=recreated, display_name="again.bin", now_ms=3
        )
        record = await repository.get_object(recreated)
    assert new_file > 0
    assert record.content_key == f"file:{_digest(1)}"


# ---------- B5：后台删除只处理旧代际，新代际与新引用保持可用 ----------


async def _seed_generation_pair(
    database: SQLiteDatabase, root: Path, *, user_id: int, tombstone: bool
) -> tuple[int, int, str]:
    """同摘要两行：旧代际（已认领删除）+ 新 ACTIVE 及其用户引用，返回 (旧 id, 新 id, 新用户文件 id)。"""
    digest = _digest(9)
    legacy = f"objects/file-{digest}"
    generation = f"{legacy}-a7"
    _write_store_file(root, legacy, b"abc")
    _write_store_file(root, generation, b"abc")
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        retired_id = await repository.create_object(
            kind="file", digest=digest, size=3, storage_path=legacy, now_ms=1
        )
        assert await repository.claim_orphan_delete(
            retired_id, now_ms=1, lease_owner=DELETE_LEASE_OWNER, lease_ttl_ms=DELETE_LEASE_TTL_MS
        )
        if tombstone:
            assert await repository.write_tombstone(
                retired_id, owner=DELETE_LEASE_OWNER, now_ms=2
            )
        fresh_id = await repository.create_object(
            kind="file", digest=digest, size=3, storage_path=generation, now_ms=3
        )
        fresh_file = await repository.add_user_file(
            user_id=user_id, content_id=fresh_id, display_name="fresh.bin", now_ms=3
        )
    return retired_id, fresh_id, fresh_file


def _make_deletion_worker(database: SQLiteDatabase, clock: FakeClock, store: FakeStore) -> ContentDeletionWorker:
    return ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
        owner=DELETE_LEASE_OWNER,
        lease_ttl_ms=DELETE_LEASE_TTL_MS,
    )


async def test_deletion_worker_removes_only_the_retired_generation(tmp_path: Path) -> None:
    """物理删除连续失败按退避重试、行保持 tombstoned；成功后只删旧路径，新引用仍可下载。"""
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    root = tmp_path / "downloads"
    retired_id, fresh_id, fresh_file = await _seed_generation_pair(
        database, root, user_id=user_id, tombstone=True
    )
    store = FakeStore(root)
    store.fail_deletes = True
    worker = _make_deletion_worker(database, clock, store)

    for failures in (1, 2):
        await worker.step_once()
        assert worker.failure_counts[retired_id] == failures
        assert store.deleted == [f"objects/file-{_digest(9)}"] * failures, "只尝试旧代际路径"
        async with SQLiteUnitOfWork(database) as uow:
            record = await ContentRepository(uow.connection).get_object(retired_id)
            assert record.deletion_state is ContentDeletionState.TOMBSTONED
        assert (root / f"objects/file-{_digest(9)}-a7").read_bytes() == b"abc", "新代际不受影响"
        clock.advance((1 if failures == 1 else 5) * 1000)  # 1 秒、5 秒退避后才允许再试

    store.fail_deletes = False
    await worker.step_once()

    assert not (root / f"objects/file-{_digest(9)}").exists()
    assert (root / f"objects/file-{_digest(9)}-a7").read_bytes() == b"abc"
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).get_object(retired_id)
        assert caught.value.code is ErrorCode.NOT_FOUND, "物理删除成功后才 finalize"
        assert (
            await ContentRepository(uow.connection).get_object(fresh_id)
        ).deletion_state is ContentDeletionState.ACTIVE
    _, _, download = _make_services(database, clock, store)
    target = await download.open_download(user_id=user_id, file_id=fresh_file)
    assert target.storage_path == f"objects/file-{_digest(9)}-a7"
    assert (root / target.storage_path).read_bytes() == b"abc"


async def test_deletion_worker_finalizes_when_the_retired_path_is_already_gone(
    tmp_path: Path,
) -> None:
    """旧路径已不存在视为该次删除已满足：直接 finalize，不重复报错，也不动新代际。"""
    database, clock = await _setup(tmp_path)
    user_id = await _create_user(database, "admin")
    root = tmp_path / "downloads"
    retired_id, fresh_id, _ = await _seed_generation_pair(
        database, root, user_id=user_id, tombstone=True
    )
    store = FakeStore(root)
    (root / f"objects/file-{_digest(9)}").unlink()  # 崩溃在物理删除之后、finalize 之前
    worker = _make_deletion_worker(database, clock, store)

    await worker.step_once()

    assert worker.failure_counts == {}
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError):
            await ContentRepository(uow.connection).get_object(retired_id)
        assert (
            await ContentRepository(uow.connection).get_object(fresh_id)
        ).deletion_state is ContentDeletionState.ACTIVE
    assert (root / f"objects/file-{_digest(9)}-a7").read_bytes() == b"abc"
