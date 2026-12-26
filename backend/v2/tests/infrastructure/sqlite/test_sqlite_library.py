from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from aria2deck.application.library.models import RootFileQuery
from aria2deck.domain.content import ContentDeletionState, ContentKind
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import PackSourceSnapshot
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import (
    DELETE_LEASE_OWNER,
    DELETE_LEASE_TTL_MS,
    ContentRepository,
)
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .query_plan import capture, explain, full_scans, matching
from .test_accounts_quota import create_user


def _digest(index: int) -> str:
    return f"{index:064x}"


async def make_object(
    database: SQLiteDatabase,
    index: int,
    *,
    kind: str = "file",
    size: int = 10,
    now_ms: int = 1,
) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await ContentRepository(uow.connection).create_object(
            kind=kind,
            digest=_digest(index),
            size=size,
            storage_path=f"objects/{index}",
            now_ms=now_ms,
        )


async def make_pack_output_job(
    database: SQLiteDatabase,
    owner_id: int,
    content_id: int,
    *,
    status: str = "done",
    output_name: str = "output.zip",
    now_ms: int = 1,
) -> int:
    """构造引用指定输出内容的打包历史；正常流程由 complete_job 写入同一状态。"""
    async with SQLiteUnitOfWork(database) as uow:
        pack_id = await PackRepository(uow.connection).create_job(
            owner_id=owner_id,
            output_name=output_name,
            pack_format="zip",
            source_size=10,
            reserved_bytes=0,
            physical_reserved_bytes=0,
            delete_source=False,
            now_ms=now_ms,
        )
        await uow.connection.execute(
            text(
                "UPDATE pack_jobs SET status = :status, step = NULL, step_progress = 100, "
                "output_content_id = :content_id, finished_at_ms = :finished_ms WHERE id = :pack_id"
            ),
            {
                "status": status,
                "content_id": content_id,
                "finished_ms": now_ms + 1,
                "pack_id": pack_id,
            },
        )
    return pack_id


async def test_user_file_listing_pages_with_real_total_and_directories_first(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    other_id = await create_user(database, "other", admin=False)
    directory_id = await make_object(database, 1, kind="directory", size=5)
    file_id = await make_object(database, 2)
    await make_object(database, 3)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=directory_id, display_name="zz-dir", now_ms=1)
        await repo.add_user_file(user_id=user_id, content_id=file_id, display_name="a-file", now_ms=2)
        await repo.add_user_file(user_id=other_id, content_id=file_id, display_name="b-file", now_ms=3)
        page_one = await repo.list_user_files(user_id=user_id, query=RootFileQuery(1, 1))
        beyond = await repo.list_user_files(user_id=user_id, query=RootFileQuery(3, 5))
    assert page_one.total == beyond.total == 2
    assert beyond.items == []
    assert [item.display_name for item in page_one.items] == ["zz-dir"]
    assert page_one.items[0].kind is ContentKind.DIRECTORY
    assert page_one.items[0].size == 5
    assert page_one.items[0].created_at_ms == 1


async def test_get_user_file_only_sees_owned_references(database: SQLiteDatabase) -> None:
    owner = await create_user(database, "admin")
    other = await create_user(database, "other", admin=False)
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        owned = await repo.add_user_file(user_id=owner, content_id=content_id, display_name="mine", now_ms=1)
        foreign = await repo.add_user_file(user_id=other, content_id=content_id, display_name="theirs", now_ms=1)
        record = await repo.get_user_file(user_id=owner, file_id=owned)
    assert record.display_name == "mine"
    assert record.content_id == content_id
    assert record.storage_path == "objects/1"
    assert record.digest == _digest(1)
    for user, file_id in ((other, owned), (owner, foreign)):
        async with SQLiteUnitOfWork(database) as uow:
            with pytest.raises(DomainError) as caught:
                await ContentRepository(uow.connection).get_user_file(user_id=user, file_id=file_id)
        assert caught.value.code is ErrorCode.NOT_FOUND


async def test_rename_user_file_validates_conflicts_and_ownership(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    first = await make_object(database, 1)
    second = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=first, display_name="one", now_ms=1)
        second_file = await repo.add_user_file(user_id=user_id, content_id=second, display_name="two", now_ms=1)
        with pytest.raises(DomainError) as caught:
            await repo.rename_user_file(user_id=user_id, file_id=second_file, new_name="one")
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
        await repo.rename_user_file(user_id=user_id, file_id=second_file, new_name="two-renamed")
        assert (await repo.get_user_file(user_id=user_id, file_id=second_file)).display_name == "two-renamed"
        with pytest.raises(DomainError):
            await repo.rename_user_file(user_id=user_id, file_id=second_file, new_name="a/b")
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).rename_user_file(user_id=user_id, file_id=999, new_name="x")
        assert caught.value.code is ErrorCode.NOT_FOUND


async def test_remove_user_file_returns_reference_count_before_delete(database: SQLiteDatabase) -> None:
    owner = await create_user(database, "admin")
    other = await create_user(database, "other", admin=False)
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        owner_file = await repo.add_user_file(user_id=owner, content_id=content_id, display_name="a", now_ms=1)
        other_file = await repo.add_user_file(user_id=other, content_id=content_id, display_name="b", now_ms=1)
        assert await repo.count_references(content_id) == 2
        assert await repo.remove_user_file(user_id=owner, file_id=owner_file) == 2
        assert await repo.remove_user_file(user_id=other, file_id=other_file) == 1
        assert await repo.count_references(content_id) == 0
        with pytest.raises(DomainError) as caught:
            await repo.remove_user_file(user_id=owner, file_id=owner_file)
        assert caught.value.code is ErrorCode.NOT_FOUND


async def test_pending_pack_sources_are_detected_per_content(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    blocked = await make_object(database, 1)
    free = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        blocked_file = await repo.add_user_file(user_id=user_id, content_id=blocked, display_name="b", now_ms=1)
        await repo.add_user_file(user_id=user_id, content_id=free, display_name="f", now_ms=1)
        pack_id = await PackRepository(uow.connection).create_job(
            owner_id=user_id,
            output_name="a.zip",
            pack_format="zip",
            source_size=10,
            reserved_bytes=10,
            physical_reserved_bytes=10,
            delete_source=True,
            now_ms=1,
        )
        await PackRepository(uow.connection).add_source(
            pack_id, PackSourceSnapshot(blocked_file, blocked, "file:" + _digest(1), "b", 1, 10)
        )
        assert await repo.has_pending_pack_sources(blocked) is True
        assert await repo.has_pending_pack_sources(free) is False
        # 终态任务的待清理来源不再占用：两个 DONE 的 delete_source 任务才不会互相卡死。
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'done', output_content_id = :out WHERE id = :id"),
            {"out": free, "id": pack_id},
        )
        assert await repo.has_pending_pack_sources(blocked) is False
        await repo.remove_user_file(user_id=user_id, file_id=blocked_file)
        assert await repo.claim_orphan_delete(
            blocked, now_ms=1, lease_owner="t", lease_ttl_ms=1
        ), "零引用内容不再被终态任务的来源阻塞"


async def test_revoke_shares_only_touches_unrevoked_rows(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        file_id = await repo.add_user_file(user_id=user_id, content_id=content_id, display_name="a", now_ms=1)
        shares = ShareRepository(uow.connection)
        await shares.create_share(
            user_id=user_id,
            user_file_id=file_id,
            code="c1",
            password_hash=None,
            expires_at_ms=None,
            max_downloads=None,
            now_ms=10,
        )
        second = await shares.create_share(
            user_id=user_id,
            user_file_id=file_id,
            code="c2",
            password_hash=None,
            expires_at_ms=None,
            max_downloads=None,
            now_ms=10,
        )
        assert await repo.revoke_shares_for_user_file(user_file_id=file_id, now_ms=20) == 2
        assert await repo.revoke_shares_for_user_file(user_file_id=file_id, now_ms=21) == 0
        revoked = await shares.get_share(second)
    assert revoked.revoked_at_ms == 20


async def test_entry_listing_pages_sorts_directories_first_and_finds_by_path(
    database: SQLiteDatabase,
) -> None:
    content_id = await make_object(database, 1, kind="directory")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        for parent, name, kind, size in [
            ("", "z-dir", "directory", 0),
            ("", "a-file", "file", 3),
            ("", "b-dir", "directory", 0),
            ("b-dir", "inner", "file", 4),
        ]:
            await repo.add_entry(
                content_id=content_id, parent_path=parent, name=name,
                entry_kind=kind, size=size, now_ms=1,
            )
        page, total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=2
        )
        empty, beyond_total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=9, limit=5
        )
        inner, inner_total = await repo.list_entries(
            content_id=content_id, parent_path="b-dir", offset=0, limit=10
        )
        found = await repo.get_entry(content_id=content_id, path="b-dir/inner")
    assert total == 3
    assert beyond_total == 3
    assert empty == []
    assert [entry.name for entry in page] == ["b-dir", "z-dir"]
    assert page[0].entry_kind is ContentKind.DIRECTORY
    assert [entry.name for entry in inner] == ["inner"]
    assert inner_total == 1
    assert found.path == "b-dir/inner"
    assert found.size == 4
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).get_entry(content_id=content_id, path="missing")
        assert caught.value.code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize("offset", [10**19, 10**30])
async def test_entry_and_storage_listings_clamp_offset_beyond_sqlite_integer(
    database: SQLiteDatabase, offset: int
) -> None:
    """用户可控 page 算出的 offset 超出 SQLite int64 时返回空页，不能 OverflowError。"""
    content_id = await make_object(database, 1, kind="directory")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_entry(
            content_id=content_id, parent_path="", name="a-file",
            entry_kind="file", size=3, now_ms=1,
        )
        first_entries, entries_total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=5
        )
        beyond_entries, beyond_entries_total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=offset, limit=5
        )
        first_objects, objects_total = await repo.list_storage_objects(offset=0, limit=5)
        beyond_objects, beyond_objects_total = await repo.list_storage_objects(
            offset=offset, limit=5
        )
    assert len(first_entries) == 1 and entries_total == 1
    assert beyond_entries == [] and beyond_entries_total == entries_total
    assert len(first_objects) == 1 and objects_total == 1
    assert beyond_objects == [] and beyond_objects_total == objects_total


async def test_search_finds_display_names_and_entry_paths_case_insensitively(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    other_id = await create_user(database, "other", admin=False)
    report_id = await make_object(database, 1)
    directory_id = await make_object(database, 2, kind="directory")
    other_content = await make_object(database, 3)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=report_id, display_name="Report.pdf", now_ms=1)
        directory_file = await repo.add_user_file(user_id=user_id, content_id=directory_id, display_name="data", now_ms=1)
        await repo.add_user_file(user_id=other_id, content_id=other_content, display_name="other-report", now_ms=1)
        for parent, name in [("", "docs"), ("docs", "REPORT-q1.txt"), ("docs", "notes.txt")]:
            await repo.add_entry(
                content_id=directory_id,
                parent_path=parent,
                name=name,
                entry_kind="directory" if name == "docs" else "file",
                size=2,
                now_ms=1,
            )
        hits, truncated = await repo.search_user_files(user_id=user_id, term="rePoRt")
        scoped, scoped_truncated = await repo.search_user_files(
            user_id=user_id, term="report", content_id=directory_id
        )
        foreign, _ = await repo.search_user_files(user_id=other_id, term="report")
    assert truncated is False
    assert [(hit.user_file_id, hit.display_name, hit.path) for hit in hits] == [
        (1, "Report.pdf", ""),
        (2, "data", "docs/REPORT-q1.txt"),
    ]
    assert hits[0].kind is ContentKind.FILE
    assert scoped_truncated is False
    assert [(hit.user_file_id, hit.path) for hit in scoped] == [(2, "docs/REPORT-q1.txt")]
    assert [(hit.display_name, hit.path) for hit in foreign] == [("other-report", "")]
    assert directory_file > 0


async def test_search_escapes_like_wildcards(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        for index, name in enumerate(["50%off.bin", "a_b.bin", "axb.bin", "plain.txt"]):
            content_id = await repo.create_object(
                kind="file",
                digest=_digest(index),
                size=1,
                storage_path=f"objects/{index}",
                now_ms=1,
            )
            await repo.add_user_file(
                user_id=user_id, content_id=content_id, display_name=name, now_ms=1
            )
        percent, _ = await repo.search_user_files(user_id=user_id, term="50%off")
        underscore, _ = await repo.search_user_files(user_id=user_id, term="a_b")
        backslash, _ = await repo.search_user_files(user_id=user_id, term="a\\b")
        wildcard, _ = await repo.search_user_files(user_id=user_id, term="%")
    assert [hit.display_name for hit in percent] == ["50%off.bin"]
    assert [hit.display_name for hit in underscore] == ["a_b.bin"]
    assert backslash == []  # 文件名不允许反斜杠，转义后不应误当通配符。
    assert [hit.display_name for hit in wildcard] == ["50%off.bin"]  # 裸 % 按字面匹配。


async def test_search_truncates_at_two_hundred_hits(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        for index in range(201):
            content_id = await repo.create_object(
                kind="file",
                digest=_digest(index),
                size=1,
                storage_path=f"objects/{index}",
                now_ms=1,
            )
            await repo.add_user_file(
                user_id=user_id, content_id=content_id, display_name=f"match-{index:03d}", now_ms=1
            )
        hits, truncated = await repo.search_user_files(user_id=user_id, term="match-")
    assert truncated is True
    assert len(hits) == 200
    assert hits[0].display_name == "match-000"
    assert hits[-1].display_name == "match-199"


async def test_concurrent_claims_allow_exactly_one_winner(database: SQLiteDatabase) -> None:
    content_id = await make_object(database, 1)

    async def claim(owner: str) -> bool:
        async with SQLiteUnitOfWork(database) as uow:
            return await ContentRepository(uow.connection).claim_orphan_delete(
                content_id, now_ms=1, lease_owner=owner, lease_ttl_ms=1000
            )

    results = await asyncio.gather(claim("w1"), claim("w2"))
    assert sorted(results) == [False, True]
    async with SQLiteUnitOfWork(database) as uow:
        record = await ContentRepository(uow.connection).get_object(content_id)
    assert record.deletion_state is ContentDeletionState.PENDING_DELETE
    assert record.delete_lease_owner in {"w1", "w2"}
    assert record.delete_lease_expires_at_ms == 1001


async def test_negative_lease_ttl_is_rejected(database: SQLiteDatabase) -> None:
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        for operation in (repo.claim_orphan_delete, repo.acquire_or_reclaim):
            with pytest.raises(DomainError) as caught:
                await operation(
                    content_id, now_ms=1, lease_owner="w1", lease_ttl_ms=-1
                )
            assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_list_deletion_candidates_requires_lease_expiry_or_ownership(
    database: SQLiteDatabase,
) -> None:
    pending_id = await make_object(database, 1)
    tombstoned_id = await make_object(database, 2)
    active_id = await make_object(database, 3)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            pending_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.claim_orphan_delete(
            tombstoned_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.write_tombstone(tombstoned_id, owner="w1", now_ms=200)
        assert [item.content_id for item in await repo.list_deletion_candidates(owner="w2", now_ms=500)] == [
            tombstoned_id
        ]
        assert [item.content_id for item in await repo.list_deletion_candidates(owner="w1", now_ms=500)] == [
            pending_id,
            tombstoned_id,
        ]
        expired = await repo.list_deletion_candidates(owner="w2", now_ms=2000)
    assert sorted(item.content_id for item in expired) == [pending_id, tombstoned_id]
    candidate = next(item for item in expired if item.content_id == pending_id)
    assert candidate.reference_count == 0
    assert candidate.storage_path == "objects/1"
    assert candidate.tombstone_path is None
    assert active_id > 0


async def test_download_handoff_is_monotonic_and_requires_active_content(
    database: SQLiteDatabase,
) -> None:
    content_id = await make_object(database, 1)
    pending_id = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.register_download_handoff(content_id, now_ms=100, grace_ms=500)
        await repo.register_download_handoff(content_id, now_ms=200, grace_ms=1000)
        await repo.register_download_handoff(content_id, now_ms=300, grace_ms=1)
        assert await repo.claim_orphan_delete(
            pending_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        with pytest.raises(DomainError) as caught:
            await repo.register_download_handoff(pending_id, now_ms=300, grace_ms=1000)
        row = (
            await uow.connection.execute(
                text("SELECT next_delete_attempt_at_ms FROM content_objects WHERE id = :id"),
                {"id": content_id},
            )
        )
    assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
    assert row.scalar_one() == 1200


async def test_deletion_writes_recheck_download_handoff_deadline(
    database: SQLiteDatabase,
) -> None:
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        await uow.connection.execute(
            text("UPDATE content_objects SET next_delete_attempt_at_ms = 5000 WHERE id = :id"),
            {"id": content_id},
        )
        assert await repo.list_deletion_candidates(owner="w1", now_ms=4999) == []
        assert not await repo.acquire_or_reclaim(
            content_id, now_ms=4999, lease_owner="w1", lease_ttl_ms=1000
        )
        assert not await repo.write_tombstone(content_id, owner="w1", now_ms=4999)
        assert [
            item.content_id
            for item in await repo.list_deletion_candidates(owner="w1", now_ms=5000)
        ] == [content_id]
        assert await repo.acquire_or_reclaim(
            content_id, now_ms=5000, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=5000)


async def test_acquire_or_reclaim_requires_expired_or_own_lease(database: SQLiteDatabase) -> None:
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000)
        assert not await repo.acquire_or_reclaim(content_id, now_ms=200, lease_owner="w2", lease_ttl_ms=1000)
        assert await repo.acquire_or_reclaim(content_id, now_ms=300, lease_owner="w1", lease_ttl_ms=5000)
        record = await repo.get_object(content_id)
        assert record.delete_lease_owner == "w1"
        assert record.delete_lease_expires_at_ms == 5300
        assert await repo.acquire_or_reclaim(content_id, now_ms=5400, lease_owner="w2", lease_ttl_ms=1000)
        record = await repo.get_object(content_id)
    assert record.delete_lease_owner == "w2"
    assert record.delete_lease_expires_at_ms == 6400


async def test_write_tombstone_requires_pending_zero_references_and_valid_lease(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    content_id = await make_object(database, 1)
    reclaimed_id = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.claim_orphan_delete(content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000)
        await repo.claim_orphan_delete(reclaimed_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000)
        assert not await repo.write_tombstone(content_id, owner="w2", now_ms=200)
        assert not await repo.write_tombstone(reclaimed_id, owner="w1", now_ms=5000)
        await uow.connection.execute(
            text(
                "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
                "VALUES (:user_id, :content_id, 'ghost', 1)"
            ),
            {"user_id": user_id, "content_id": content_id},
        )
        assert not await repo.write_tombstone(content_id, owner="w1", now_ms=300)
        await uow.connection.execute(text("DELETE FROM user_files WHERE content_id = :id"), {"id": content_id})
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=300)
        record = await repo.get_object(content_id)
        assert record.deletion_state is ContentDeletionState.TOMBSTONED
        assert record.tombstone_path == "objects/1"
        assert not await repo.write_tombstone(content_id, owner="w1", now_ms=400)


async def test_finalize_tombstoned_is_idempotent_and_cascades_entries(database: SQLiteDatabase) -> None:
    content_id = await make_object(database, 1, kind="directory")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_entry(
            content_id=content_id, parent_path="", name="child",
            entry_kind="file", size=2, now_ms=1,
        )
        await repo.claim_orphan_delete(content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000)
        assert not await repo.finalize_tombstoned(content_id)
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=200)
        assert await repo.finalize_tombstoned(content_id)
        assert not await repo.finalize_tombstoned(content_id)
    async with database.connection() as connection:
        objects = (
            await connection.execute(
                text("SELECT COUNT(*) FROM content_objects WHERE id = :id"), {"id": content_id}
            )
        ).scalar_one()
        entries = (
            await connection.execute(
                text("SELECT COUNT(*) FROM content_entries WHERE content_id = :id"), {"id": content_id}
            )
        ).scalar_one()
    assert objects == 0
    assert entries == 0


async def test_finalize_tombstoned_marks_done_pack_history_and_deletes_content(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    content_id = await make_object(database, 1, size=32)
    first_pack = await make_pack_output_job(database, user_id, content_id, output_name="first.zip")
    second_pack = await make_pack_output_job(database, user_id, content_id, output_name="second.zip")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=200)
        assert await repo.finalize_tombstoned(content_id) is True
        assert await repo.finalize_tombstoned(content_id) is False
    async with database.connection() as connection:
        objects = (
            await connection.execute(
                text("SELECT COUNT(*) FROM content_objects WHERE id = :id"), {"id": content_id}
            )
        ).scalar_one()
        jobs = (
            await connection.execute(
                text(
                    "SELECT id, status, error_code, output_content_id, output_name, pack_format, "
                    "source_size, created_at_ms, finished_at_ms FROM pack_jobs ORDER BY id"
                )
            )
        ).all()
    assert objects == 0
    assert [tuple(row) for row in jobs] == [
        (first_pack, "failed", "pack_output_deleted", None, "first.zip", "zip", 10, 1, 2),
        (second_pack, "failed", "pack_output_deleted", None, "second.zip", "zip", 10, 1, 2),
    ]


async def test_finalize_tombstoned_ignores_active_and_pending_targets_and_their_history(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    active_id = await make_object(database, 1)
    pending_id = await make_object(database, 2)
    active_pack = await make_pack_output_job(database, user_id, active_id, output_name="active.zip")
    pending_pack = await make_pack_output_job(
        database, user_id, pending_id, output_name="pending.zip"
    )
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            pending_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert not await repo.finalize_tombstoned(active_id)
        assert not await repo.finalize_tombstoned(pending_id)
        assert (await repo.get_object(active_id)).deletion_state is ContentDeletionState.ACTIVE
        assert (
            await repo.get_object(pending_id)
        ).deletion_state is ContentDeletionState.PENDING_DELETE
        jobs = (
            await uow.connection.execute(
                text(
                    "SELECT id, status, error_code, output_content_id FROM pack_jobs ORDER BY id"
                )
            )
        ).all()
    assert [tuple(row) for row in jobs] == [
        (active_pack, "done", None, active_id),
        (pending_pack, "done", None, pending_id),
    ]


async def test_finalize_tombstoned_fails_closed_on_abnormal_output_history(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    content_id = await make_object(database, 1)
    failed_pack = await make_pack_output_job(
        database, user_id, content_id, status="failed", output_name="failed.zip"
    )
    cancelled_pack = await make_pack_output_job(
        database, user_id, content_id, status="cancelled", output_name="cancelled.zip"
    )
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=200)
    with pytest.raises(IntegrityError):
        async with SQLiteUnitOfWork(database) as uow:
            await ContentRepository(uow.connection).finalize_tombstoned(content_id)
    async with database.connection() as connection:
        state = (
            await connection.execute(
                text("SELECT deletion_state FROM content_objects WHERE id = :id"),
                {"id": content_id},
            )
        ).scalar_one()
        jobs = (
            await connection.execute(
                text("SELECT id, status, error_code, output_content_id FROM pack_jobs ORDER BY id")
            )
        ).all()
    assert state == "tombstoned"
    assert [tuple(row) for row in jobs] == [
        (failed_pack, "failed", None, content_id),
        (cancelled_pack, "cancelled", None, content_id),
    ]


async def test_finalize_tombstoned_rolls_back_history_update_when_delete_fails(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    late_user_id = await create_user(database, "late", admin=False)
    content_id = await make_object(database, 1)
    pack_id = await make_pack_output_job(database, user_id, content_id, output_name="kept.zip")
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=100, lease_owner="w1", lease_ttl_ms=1000
        )
        assert await repo.write_tombstone(content_id, owner="w1", now_ms=200)
    # tombstone 后回填新引用：UPDATE 仍命中 done 历史，随后 DELETE 被 user_files 的 RESTRICT 拒绝。
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "INSERT INTO user_files (user_id, content_id, display_name, created_at_ms) "
                "VALUES (:user_id, :content_id, 'late', 300)"
            ),
            {"user_id": late_user_id, "content_id": content_id},
        )
    with pytest.raises(IntegrityError):
        async with SQLiteUnitOfWork(database) as uow:
            await ContentRepository(uow.connection).finalize_tombstoned(content_id)
    async with database.connection() as connection:
        state = (
            await connection.execute(
                text("SELECT deletion_state FROM content_objects WHERE id = :id"),
                {"id": content_id},
            )
        ).scalar_one()
        job = (
            await connection.execute(
                text(
                    "SELECT id, status, error_code, output_content_id FROM pack_jobs WHERE id = :id"
                ),
                {"id": pack_id},
            )
        ).one()
        late_references = (
            await connection.execute(
                text(
                    "SELECT COUNT(*) FROM user_files "
                    "WHERE user_id = :user_id AND content_id = :content_id"
                ),
                {"user_id": late_user_id, "content_id": content_id},
            )
        ).scalar_one()
    assert state == "tombstoned"
    assert tuple(job) == (pack_id, "done", None, content_id)
    assert late_references == 1


async def test_storage_objects_listing_filters_orphans_and_searches_paths(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database, "admin")
    referenced = await make_object(database, 11)
    orphan = await make_object(database, 22)
    free = await make_object(database, 33)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=referenced, display_name="a", now_ms=1)
        everything, total = await repo.list_storage_objects(offset=0, limit=10)
        orphans, orphan_total = await repo.list_storage_objects(offset=0, limit=10, orphans_only=True)
        searched, search_total = await repo.list_storage_objects(offset=0, limit=10, search="2")
        empty, empty_total = await repo.list_storage_objects(offset=0, limit=10, search="nothing")
        page, page_total = await repo.list_storage_objects(offset=0, limit=2, search="objects/")
        beyond, beyond_total = await repo.list_storage_objects(offset=9, limit=5, search="objects/")
    assert total == 3
    assert {item.content_id for item in everything} == {referenced, orphan, free}
    by_id = {item.content_id: item for item in everything}
    assert by_id[referenced].reference_count == 1
    assert by_id[orphan].reference_count == 0
    assert by_id[orphan].storage_path == "objects/22"
    assert orphan_total == 2
    assert {item.content_id for item in orphans} == {orphan, free}
    assert search_total == 1
    assert [item.content_id for item in searched] == [orphan]
    assert empty == []
    assert empty_total == 0
    assert page_total == 3
    assert len(page) == 2
    assert beyond == []
    assert beyond_total == 3


async def test_list_referencing_users_returns_rows_and_empty_for_zero_references(
    database: SQLiteDatabase,
) -> None:
    first = await create_user(database, "admin")
    second = await create_user(database, "other", admin=False)
    content_id = await make_object(database, 1)
    orphan_id = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=first, content_id=content_id, display_name="a", now_ms=7)
        await repo.add_user_file(user_id=second, content_id=content_id, display_name="b", now_ms=8)
        referencing = await repo.list_referencing_users(content_id)
        assert await repo.list_referencing_users(orphan_id) == []
    assert [(row.user_id, row.username, row.display_name) for row in referencing] == [
        (first, "admin", "a"),
        (second, "other", "b"),
    ]
    assert referencing[0].referenced_at_ms == 7


async def test_accept_orphan_deletes_reports_mixed_results(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    orphan = await make_object(database, 1)
    referenced = await make_object(database, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=referenced, display_name="a", now_ms=1)
        results = await repo.accept_orphan_deletes(
            [orphan, referenced, 999],
            now_ms=10,
            lease_owner=DELETE_LEASE_OWNER,
            lease_ttl_ms=DELETE_LEASE_TTL_MS,
        )
        orphan_state = (await repo.get_object(orphan)).deletion_state
        referenced_state = (await repo.get_object(referenced)).deletion_state
    assert results == [(orphan, True), (referenced, False), (999, False)]
    assert orphan_state is ContentDeletionState.PENDING_DELETE
    assert referenced_state is ContentDeletionState.ACTIVE


async def test_cleanup_user_claims_orphans_with_delete_lease(database: SQLiteDatabase) -> None:
    user_id = await create_user(database, "admin")
    content_id = await make_object(database, 1)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        await repo.add_user_file(user_id=user_id, content_id=content_id, display_name="a", now_ms=1)
        await repo.cleanup_user(user_id=user_id, now_ms=100)
        record = await repo.get_object(content_id)
    assert record.deletion_state is ContentDeletionState.PENDING_DELETE
    assert record.delete_lease_owner == DELETE_LEASE_OWNER
    assert record.delete_lease_expires_at_ms == 100 + DELETE_LEASE_TTL_MS


# --- 删除候选拆分：tombstoned / pending_delete 各走自己的部分索引 ---

# 旧实现用一条 OR 查询。这里保留它的原文作为等价基准：拆分后的两段结果并集必须与它一致。
_LEGACY_OR_CANDIDATES = """
SELECT content_objects.id, content_objects.deletion_state, content_objects.storage_path,
       content_objects.tombstone_path,
       (SELECT count(*) FROM user_files
        WHERE user_files.content_id = content_objects.id) AS reference_count
FROM content_objects
WHERE content_objects.deletion_state = 'tombstoned'
   OR (content_objects.deletion_state = 'pending_delete'
       AND (content_objects.delete_lease_owner = :owner
            OR content_objects.delete_lease_owner IS NULL
            OR content_objects.delete_lease_expires_at_ms <= :now_ms)
       AND (content_objects.next_delete_attempt_at_ms IS NULL
            OR content_objects.next_delete_attempt_at_ms <= :now_ms))
ORDER BY content_objects.id
"""


async def _seed_deletion_states(database: SQLiteDatabase) -> None:
    """覆盖候选判定的每个分支：两种非活跃状态 × 引用 × 租约 × 交接期限。

    全部建行都在同一个工作单元里：池只有 2 条连接，嵌套 UoW 会自锁。
    """
    now_ms = 10_000
    user_id = await create_user(database, "candidate-owner")
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)

        async def make(index: int) -> int:
            return await repository.create_object(
                kind="file",
                digest=_digest(index),
                size=10,
                storage_path=f"objects/{index}",
                now_ms=now_ms,
            )

        # active 且无引用：不在候选集合里，只作对照。
        active_id = await make(1)
        assert active_id == 1
        held_lease = await make(2)
        free_lease = await make(3)
        expired_lease = await make(4)
        other_owner = await make(5)
        referenced = await make(6)
        handoff = await make(7)
        tombstoned = await make(8)
        tombstoned_with_handoff = await make(9)
        await repository.add_user_file(
            user_id=user_id, content_id=referenced, display_name="kept.bin", now_ms=now_ms
        )
        for content_id, owner, ttl in (
            (held_lease, "worker-a", 60_000),
            (free_lease, "worker-a", 60_000),
            (expired_lease, "worker-a", 1),
            (other_owner, "worker-b", 60_000),
            (handoff, "worker-a", 60_000),
            (tombstoned, "worker-a", 60_000),
            (tombstoned_with_handoff, "worker-a", 60_000),
        ):
            assert await repository.claim_orphan_delete(
                content_id, now_ms=now_ms, lease_owner=owner, lease_ttl_ms=ttl
            )
        # 有引用的内容 claim_orphan_delete 会拒绝（引用未排空），直接落状态模拟「已排空后又被引用」。
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET deletion_state = 'pending_delete', "
                "delete_lease_owner = 'worker-a', delete_lease_expires_at_ms = :expires "
                "WHERE id = :id"
            ),
            {"expires": now_ms + 60_000, "id": referenced},
        )
        assert await repository.write_tombstone(tombstoned, owner="worker-a", now_ms=now_ms)
        assert await repository.write_tombstone(
            tombstoned_with_handoff, owner="worker-a", now_ms=now_ms
        )

    # 用一个独立的短工作单元调整租约与交接期限，避开嵌套 UoW。
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET delete_lease_owner = NULL, "
                "delete_lease_expires_at_ms = NULL WHERE id = :id"
            ),
            {"id": free_lease},
        )
        await uow.connection.execute(
            text("UPDATE content_objects SET next_delete_attempt_at_ms = :due WHERE id IN (:a, :b)"),
            {"due": now_ms + 60_000, "a": handoff, "b": tombstoned_with_handoff},
        )


@pytest.mark.parametrize("owner", ["worker-a", "worker-b", "worker-c"])
@pytest.mark.parametrize("now_ms", [10_000, 10_500, 20_000])
async def test_deletion_candidates_match_the_legacy_or_query(
    database: SQLiteDatabase, owner: str, now_ms: int
) -> None:
    """拆分只改查询形状：同一份数据、同一组参数下候选集合必须与旧 OR 查询完全一致。"""
    await _seed_deletion_states(database)

    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        actual = await repository.list_deletion_candidates(owner=owner, now_ms=now_ms)
        legacy_rows = (
            await uow.connection.execute(
                text(_LEGACY_OR_CANDIDATES), {"owner": owner, "now_ms": now_ms}
            )
        ).mappings().all()

    actual_view = sorted(
        (item.content_id, item.deletion_state.value, item.reference_count, item.tombstone_path)
        for item in actual
    )
    legacy_view = sorted(
        (
            int(row["id"]),
            str(row["deletion_state"]),
            int(row["reference_count"]),
            row["tombstone_path"],
        )
        for row in legacy_rows
    )
    assert actual_view == legacy_view


async def test_deletion_candidates_cover_every_documented_branch(
    database: SQLiteDatabase,
) -> None:
    """固定每个分支的期望归属，避免等价测试因两侧同时退化而失效。"""
    await _seed_deletion_states(database)

    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        # worker-a 在自己租约未过期时就看得到：自己持有（2）、他人持有但已过期（4）、
        # 无人持有（3）、两个墓碑（8、9）；7 号交接期限 now+60s 未到，不进入候选。
        owned = await repository.list_deletion_candidates(owner="worker-a", now_ms=10_000)
        # worker-c 只能看无人持有（3）与墓碑（8、9）；2、5 号租约未过期且不是它的。
        other = await repository.list_deletion_candidates(owner="worker-c", now_ms=10_000)
        # 4 号租约 ttl=1，过期后任何人可接手。
        after_expiry = await repository.list_deletion_candidates(
            owner="worker-c", now_ms=10_002
        )

    assert sorted(item.content_id for item in owned) == [2, 3, 4, 6, 8, 9]
    assert sorted(item.content_id for item in other) == [3, 8, 9]
    assert sorted(item.content_id for item in after_expiry) == [3, 4, 8, 9]
    # 引用计数是删除判定的输入：6 号仍有 user_files 引用，必须报 1 而不是恒为 0。
    referenced = next(item for item in owned if item.content_id == 6)
    assert referenced.reference_count == 1
    assert all(item.reference_count == 0 for item in owned if item.content_id != 6)
    # 7 号交接期限未到，只有在期限后一轮才出现。
    async with SQLiteUnitOfWork(database) as uow:
        later = await ContentRepository(uow.connection).list_deletion_candidates(
            owner="worker-a", now_ms=70_000
        )
    assert 7 in {item.content_id for item in later}
    assert 1 not in {item.content_id for item in later}


# 规模要大到计划器确实会评估索引：行数太少时无论有没有部分索引都直接扫完全表，
# 计划与索引无关，测试就失去意义。
_SCALED_OBJECTS = 4000


async def _seed_scaled_objects(database: SQLiteDatabase) -> None:
    """灌入混合删除状态的内容对象：绝大多数 active，少量墓碑与待删除。

    生产型分布就是这种形状：候选只占总量的一小部分，全表扫描要为每一行付代价。
    """
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.exec_driver_sql(
            "INSERT INTO content_objects (content_key, kind, digest, size, storage_path, "
            "deletion_state, delete_retry_count, tombstone_path, created_at_ms, updated_at_ms) "
            "WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total) "
            "SELECT 'key-' || v, 'file', printf('%064x', v), 10, 'objects/' || v, "
            "CASE WHEN v % 50 = 0 THEN 'tombstoned' "
            "WHEN v % 25 = 0 THEN 'pending_delete' ELSE 'active' END, "
            "0, CASE WHEN v % 50 = 0 THEN 'trash/' || v ELSE NULL END, 1, 1 FROM seq",
            {"total": _SCALED_OBJECTS},
        )


async def test_deletion_candidate_queries_use_partial_indexes(
    database: SQLiteDatabase,
) -> None:
    """用仓储真正下发的语句验计划：两段各命中自己的部分索引，不出现整表扫描。"""
    await _seed_scaled_objects(database)

    async def run() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await ContentRepository(uow.connection).list_deletion_candidates(
                owner="worker-a", now_ms=10_000
            )

    statements = matching(await capture(database, run), "FROM content_objects")
    assert len(statements) == 2, [statement for statement, _ in statements]

    async with database.connection() as connection:
        plans = [await explain(connection, statement) for statement in statements]

    tombstone_plan, pending_plan = plans
    assert any("ix_content_objects_tombstoned" in line for line in tombstone_plan), tombstone_plan
    assert any(
        "ix_content_objects_pending_delete" in line for line in pending_plan
    ), pending_plan
    # 部分索引上的 `SCAN ... USING INDEX` 只遍历那一小段；裸 SCAN 才是逐行全表。
    assert full_scans(tombstone_plan + pending_plan) == [], plans
    # 两个分支仍用绑定参数传状态（单值等值可以匹配部分索引谓词），
    # 命中索引靠的是查询形状，不是把值拼进 SQL。
    for sql, parameters in statements:
        assert "tombstoned" not in sql and "pending_delete" not in sql, sql
        assert {"tombstoned", "pending_delete"} & set(parameters), (sql, parameters)


async def test_content_key_lookups_use_partial_indexes(database: SQLiteDatabase) -> None:
    """find_object_by_key 命中 ACTIVE 部分唯一索引；has_retired_object 两条查询各走自己的部分索引。"""
    await _seed_scaled_objects(database)

    async def run() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            content = ContentRepository(uow.connection)
            await content.find_object_by_key("key-3")
            await content.has_retired_object("key-100")  # 100 是 50 的倍数：墓碑行

    # get_object 的整行回读也含 content_key 列，按谓词筛出三条按内容键查找的语句。
    statements = matching(await capture(database, run), "content_key = ?")
    assert len(statements) == 3, [sql for sql, _ in statements]
    async with database.connection() as connection:
        active_plan, pending_plan, tombstoned_plan = [
            await explain(connection, statement) for statement in statements
        ]

    assert any("uq_content_objects_active_key" in line for line in active_plan), active_plan
    assert any("ix_content_objects_pending_delete" in line for line in pending_plan), pending_plan
    assert any("ix_content_objects_tombstoned" in line for line in tombstoned_plan), tombstoned_plan
    assert full_scans(active_plan + pending_plan + tombstoned_plan) == [], (
        active_plan,
        pending_plan,
        tombstoned_plan,
    )
