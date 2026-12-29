from __future__ import annotations

import pytest
from sqlalchemy import text

from aria2deck.domain.content import ContentDeletionState, ContentKind
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .test_accounts_quota import HASH, create_user


async def object_id(database: SQLiteDatabase, digest: str = HASH) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await ContentRepository(uow.connection).create_object(kind="file", digest=digest, size=10, storage_path="objects/" + digest[:4], now_ms=1)


async def test_retired_object_allows_a_new_active_object_with_the_same_key(
    database: SQLiteDatabase,
) -> None:
    """标记删除的旧代际立即退出去重：同键新对象可以立即创建，两行并存且路径不同。"""
    retired_id = await object_id(database)
    key = "file:" + HASH
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            retired_id, now_ms=1, lease_owner="content-deletion", lease_ttl_ms=1000
        )
        assert await repo.find_object_by_key(key) is None, "非 ACTIVE 行不再参与去重"
        assert await repo.has_retired_object(key)

        fresh_id = await repo.create_object(
            kind="file", digest=HASH, size=10, storage_path=f"objects/file-{HASH}-a2", now_ms=2
        )

        assert fresh_id != retired_id
        active = await repo.find_object_by_key(key)
        assert active is not None and active.id == fresh_id
        assert active.storage_path == f"objects/file-{HASH}-a2"
        retired = await repo.get_object(retired_id)
        assert retired.deletion_state is ContentDeletionState.PENDING_DELETE
        assert retired.storage_path == "objects/" + HASH[:4]
        # 部分唯一索引只放行「一个 ACTIVE + 若干非 ACTIVE」：第二个 ACTIVE 同键仍拒绝。
        with pytest.raises(DomainError) as caught:
            await repo.create_object(
                kind="file", digest=HASH, size=10, storage_path=f"objects/file-{HASH}-a3", now_ms=3
            )
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
        # 路径全表唯一不因代际而放松。
        with pytest.raises(DomainError) as caught:
            await repo.create_object(
                kind="file", digest="e" * 64, size=1, storage_path=f"objects/file-{HASH}-a2", now_ms=3
            )
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE


async def test_has_retired_object_covers_pending_and_tombstoned_only(database: SQLiteDatabase) -> None:
    content_id = await object_id(database)
    key = "file:" + HASH
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert not await repo.has_retired_object(key)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=1, lease_owner="worker", lease_ttl_ms=1000
        )
        assert await repo.has_retired_object(key)
        assert await repo.write_tombstone(content_id, owner="worker", now_ms=2)
        assert await repo.has_retired_object(key)
        assert await repo.finalize_tombstoned(content_id)
        assert not await repo.has_retired_object(key), "旧行 finalize 后不再阻塞"
        assert not await repo.has_retired_object("file:" + "0" * 64)


async def test_content_key_and_canonical_path_are_unique(database: SQLiteDatabase) -> None:
    await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        with pytest.raises(DomainError) as caught:
            await repo.create_object(kind="file", digest=HASH, size=10, storage_path="objects/other", now_ms=1)
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
        with pytest.raises(DomainError):
            await repo.create_object(kind="directory", digest=HASH, size=10, storage_path="objects/abab", now_ms=1)
        directory_id = await repo.create_object(kind="directory", digest=HASH, size=10, storage_path="objects/directory", now_ms=1)
        assert (await repo.get_object(directory_id)).kind.value == "directory"


async def test_find_by_storage_path_and_list_all_storage_paths_match_written_rows(
    database: SQLiteDatabase,
) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.find_by_storage_path("objects/file-" + "a" * 64) is None
        assert await repo.list_all_storage_paths() == set()

    first = f"objects/file-{'a' * 64}"
    second = f"objects/directory-{'b' * 64}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        first_id = await repo.create_object(
            kind="file", digest="a" * 64, size=10, storage_path=first, now_ms=1
        )
        await repo.create_object(
            kind="directory", digest="b" * 64, size=20, storage_path=second, now_ms=1
        )
        found = await repo.find_by_storage_path(first)
        assert found is not None
        assert (found.id, found.kind, found.size, found.storage_path) == (
            first_id,
            ContentKind.FILE,
            10,
            first,
        )
        assert await repo.find_by_storage_path(second + "-missing") is None
        assert await repo.list_all_storage_paths() == {first, second}


async def test_content_path_validation_runs_before_persistence(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        with pytest.raises(DomainError):
            await repo.create_object(kind="file", digest="bad", size=1, storage_path="objects/a", now_ms=1)
        with pytest.raises(DomainError):
            await repo.create_object(kind="file", digest=HASH, size=1, storage_path="/absolute", now_ms=1)


async def test_user_file_references_have_independent_ownership_and_unique_names(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        first = await repo.add_user_file(user_id=owner, content_id=content_id, display_name="same", now_ms=1)
        second = await repo.add_user_file(user_id=other, content_id=content_id, display_name="same", now_ms=1)
        assert first != second
        with pytest.raises(DomainError):
            await repo.add_user_file(user_id=owner, content_id=content_id, display_name="another", now_ms=1)
        other_content = await repo.create_object(kind="file", digest="cd" * 32, size=5, storage_path="objects/cd", now_ms=1)
        with pytest.raises(DomainError):
            await repo.add_user_file(user_id=owner, content_id=other_content, display_name="same", now_ms=1)


async def test_directory_entries_are_unique_by_full_path(database: SQLiteDatabase) -> None:
    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        entry_id = await repo.add_entry(content_id=content_id, parent_path="", name="a", entry_kind="file", size=10, now_ms=1)
        assert entry_id > 0
        with pytest.raises(DomainError):
            await repo.add_entry(content_id=content_id, parent_path="", name="a", entry_kind="file", size=10, now_ms=1)
        with pytest.raises(DomainError):
            await repo.add_entry(content_id=content_id, parent_path="../", name="a", entry_kind="file", size=10, now_ms=1)


async def test_list_files_returns_only_real_entries_sorted_by_path(
    database: SQLiteDatabase,
) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory",
            digest=HASH,
            size=30,
            storage_path="objects/directory",
            now_ms=1,
        )
        for parent_path, name, entry_kind, size in (
            ("", "z.bin", "file", 20),
            ("", "folder", "directory", 0),
            ("folder", "a.bin", "file", 10),
        ):
            await repo.add_entry(
                content_id=content_id,
                parent_path=parent_path,
                name=name,
                entry_kind=entry_kind,
                size=size,
                now_ms=1,
            )

        files = await repo.list_files(content_id)

    assert [(entry.path, entry.size) for entry in files] == [
        ("folder/a.bin", 10),
        ("z.bin", 20),
    ]


async def test_entry_listing_sorts_entire_directory_before_paging(
    database: SQLiteDatabase,
) -> None:
    """F4：排序发生在分页前。201 个文件按大小降序时，名称顺序第 2 页的全局最大文件必须落在第 1 页首位。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory", digest=HASH, size=sum(range(201)), storage_path="objects/dir201", now_ms=1,
        )
        for index in range(201):
            await repo.add_entry(
                content_id=content_id, parent_path="", name=f"f{index:03d}.bin",
                entry_kind="file", size=index, now_ms=1,
            )
        first, total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=200, sort="size", order="desc",
        )
        second, second_total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=200, limit=200, sort="size", order="desc",
        )

    assert total == second_total == 201
    assert first[0].name == "f200.bin", "全局最大文件必须进入第 1 页首位"
    combined = [entry.name for entry in (*first, *second)]
    assert len(combined) == len(set(combined)) == 201, "跨页无重复、无遗漏"
    assert combined == [f"f{index:03d}.bin" for index in range(200, -1, -1)]


@pytest.mark.parametrize("sort", ["name", "size", "modified_at_ms"])
@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_entry_listing_keeps_directories_first_for_every_sort(
    database: SQLiteDatabase, sort: str, order: str,
) -> None:
    """F4：任何白名单字段与方向下，目录都排在文件之前。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory", digest=HASH, size=8, storage_path="objects/dirs-first", now_ms=1,
        )
        for name, entry_kind, size in [
            ("m-dir", "directory", 0),
            ("a.bin", "file", 3),
            ("z-dir", "directory", 0),
            ("b.bin", "file", 1),
        ]:
            await repo.add_entry(
                content_id=content_id, parent_path="", name=name,
                entry_kind=entry_kind, size=size, now_ms=1,
            )
        page, total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
            sort=sort, order=order,  # type: ignore[arg-type]
        )

    # 目录恒在前；name 方向作用于同组内部（desc 时 z-dir 先于 m-dir），
    # size/modified_at_ms 同值时按名称升序稳定次序。
    expected = {
        ("name", "asc"): ["m-dir", "z-dir", "a.bin", "b.bin"],
        ("name", "desc"): ["z-dir", "m-dir", "b.bin", "a.bin"],
        ("size", "asc"): ["m-dir", "z-dir", "b.bin", "a.bin"],
        ("size", "desc"): ["m-dir", "z-dir", "a.bin", "b.bin"],
        ("modified_at_ms", "asc"): ["m-dir", "z-dir", "a.bin", "b.bin"],
        ("modified_at_ms", "desc"): ["m-dir", "z-dir", "a.bin", "b.bin"],
    }[(sort, order)]
    assert total == 4
    assert [entry.name for entry in page] == expected


async def test_entry_listing_modified_at_uses_real_time_and_nulls_stay_last(
    database: SQLiteDatabase,
) -> None:
    """F4：时间排序用真实字段（名称顺序与时间顺序相反），NULL 在升降序中都固定在最后。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory", digest=HASH, size=6, storage_path="objects/by-time", now_ms=1,
        )
        for name, size in [("a.bin", 3), ("b.bin", 1), ("c.bin", 2)]:
            await repo.add_entry(
                content_id=content_id, parent_path="", name=name,
                entry_kind="file", size=size, now_ms=1,
            )
        # b 最早、c 居中、a 无时间：名称序 a,b,c 与时间序无关，时间序 b,c,a(a 最后)。
        for name, modified in [("b.bin", 100), ("c.bin", 200), ("a.bin", None)]:
            await uow.connection.execute(
                text("UPDATE content_entries SET modified_at_ms = :ms WHERE content_id = :cid AND name = :name"),
                {"ms": modified, "cid": content_id, "name": name},
            )
        newest, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
            sort="modified_at_ms", order="desc",
        )
        oldest, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
            sort="modified_at_ms", order="asc",
        )

    assert [entry.name for entry in newest] == ["c.bin", "b.bin", "a.bin"]
    assert [entry.name for entry in oldest] == ["b.bin", "c.bin", "a.bin"]


async def test_entry_listing_breaks_ties_by_name_across_pages(
    database: SQLiteDatabase,
) -> None:
    """F4：大小或时间相同的条目按名称升序形成稳定次序，翻页不重复不遗漏。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory", digest=HASH, size=25, storage_path="objects/ties", now_ms=1,
        )
        for name, size in [("b.bin", 5), ("a.bin", 5), ("c.bin", 5), ("z.bin", 9)]:
            await repo.add_entry(
                content_id=content_id, parent_path="", name=name,
                entry_kind="file", size=size, now_ms=1,
            )
        page_one, total = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=3, sort="size", order="desc",
        )
        page_two, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=3, limit=3, sort="size", order="desc",
        )

    assert total == 4
    combined = [entry.name for entry in (*page_one, *page_two)]
    assert combined == ["z.bin", "a.bin", "b.bin", "c.bin"], "同大小按名称升序稳定分页"


async def test_entry_listing_default_order_matches_legacy_name_sort(
    database: SQLiteDatabase,
) -> None:
    """F4：不传排序参数时保持旧的（目录优先、名称升序）顺序，与显式 name/asc 一致。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="directory", digest=HASH, size=4, storage_path="objects/default-order", now_ms=1,
        )
        for name, entry_kind, size in [
            ("b-bin", "directory", 0),
            ("c.bin", "file", 2),
            ("a-bin", "directory", 0),
            ("b.bin", "file", 3),
        ]:
            await repo.add_entry(
                content_id=content_id, parent_path="", name=name,
                entry_kind=entry_kind, size=size, now_ms=1,
            )
        default, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
        )
        explicit, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
            sort="name", order="asc",
        )
        reversed_names, _ = await repo.list_entries(
            content_id=content_id, parent_path="", offset=0, limit=10,
            sort="name", order="desc",
        )

    expected = ["a-bin", "b-bin", "b.bin", "c.bin"]
    assert [entry.name for entry in default] == expected
    assert [entry.name for entry in explicit] == expected
    assert [entry.name for entry in reversed_names] == ["b-bin", "a-bin", "c.bin", "b.bin"]


async def test_pending_delete_content_rejects_new_references(database: SQLiteDatabase) -> None:
    user_id = await create_user(database)
    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        assert await repo.claim_orphan_delete(
            content_id, now_ms=1, lease_owner="content-deletion", lease_ttl_ms=1000
        )
        assert (await repo.get_object(content_id)).deletion_state.value == "pending_delete"
        with pytest.raises(DomainError) as caught:
            await repo.add_user_file(user_id=user_id, content_id=content_id, display_name="a", now_ms=1)
        assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
        assert not await repo.claim_orphan_delete(
            content_id, now_ms=2, lease_owner="content-deletion", lease_ttl_ms=1000
        )


async def test_existing_reference_and_pending_pack_source_block_physical_delete_claim(database: SQLiteDatabase) -> None:
    user_id = await create_user(database)
    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        file_id = await content.add_user_file(user_id=user_id, content_id=content_id, display_name="a", now_ms=1)
        assert not await content.claim_orphan_delete(
            content_id, now_ms=1, lease_owner="content-deletion", lease_ttl_ms=1000
        )
        pack_id = await PackRepository(uow.connection).create_job(owner_id=user_id, output_name="a.zip", pack_format="zip", source_size=10, reserved_bytes=10, physical_reserved_bytes=10, delete_source=True, now_ms=1)
        from aria2deck.domain.packs import PackSourceSnapshot
        await PackRepository(uow.connection).add_source(pack_id, PackSourceSnapshot(file_id, content_id, "file:" + HASH, "a", 1, 10))
        await uow.connection.execute(text("DELETE FROM user_files WHERE id = :id"), {"id": file_id})
        assert not await content.claim_orphan_delete(
            content_id, now_ms=2, lease_owner="content-deletion", lease_ttl_ms=1000
        )
        await uow.connection.execute(text("UPDATE pack_sources SET cleanup_status = 'kept'"))
        assert await content.claim_orphan_delete(
            content_id, now_ms=3, lease_owner="content-deletion", lease_ttl_ms=1000
        )


async def test_pack_sources_do_not_have_current_file_or_content_foreign_keys(database: SQLiteDatabase) -> None:
    async with database.connection() as connection:
        rows = (await connection.execute(text("SELECT \"table\" FROM pragma_foreign_key_list('pack_sources')"))).scalars().all()
    assert set(rows) == {"pack_jobs"}


async def test_content_repository_rejects_invalid_kind_size_and_missing_records(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        with pytest.raises(DomainError):
            await repo.create_object(kind="link", digest=HASH, size=1, storage_path="objects/a", now_ms=1)
        with pytest.raises(DomainError):
            await repo.create_object(kind="file", digest=HASH, size=-1, storage_path="objects/a", now_ms=1)
        with pytest.raises(DomainError) as caught:
            await repo.get_object(999)
        assert caught.value.code is ErrorCode.NOT_FOUND
        content_id = await repo.create_object(kind="file", digest=HASH, size=1, storage_path="objects/a", now_ms=1)
        with pytest.raises(DomainError):
            await repo.add_entry(content_id=content_id, parent_path="", name="a", entry_kind="link", size=1, now_ms=1)
        with pytest.raises(DomainError):
            await repo.add_entry(content_id=content_id, parent_path="", name="a", entry_kind="file", size=-1, now_ms=1)


# --- 回归（D5）：认领必须保护其他未完成 consumption 的同内容 attempt ---
async def test_claim_orphan_delete_is_blocked_by_other_unconsumed_attempt(
    database: SQLiteDatabase,
) -> None:
    from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository

    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        downloads = DownloadRepository(uow.connection)
        repo = ContentRepository(uow.connection)
        first_source = await downloads.create_source(
            kind="http", resource_key="http:d5-a", payload_json="{}", options_json="{}",
            selected_file_indexes_json=None, display_name="a", display_uri=None, now_ms=1,
        )
        second_source = await downloads.create_source(
            kind="http", resource_key="http:d5-b", payload_json="{}", options_json="{}",
            selected_file_indexes_json=None, display_name="b", display_uri=None, now_ms=1,
        )
        current = await downloads.create_attempt(
            source_id=first_source, resource_key="http:d5-a", gid="a" * 16, now_ms=1
        )
        other = await downloads.create_attempt(
            source_id=second_source, resource_key="http:d5-b", gid="b" * 16, now_ms=1
        )
        for attempt_id, gid in ((current, "a" * 16), (other, "b" * 16)):
            await downloads.begin_completion(
                attempt_id, expected_gid=gid, content_id=content_id, now_ms=2
            )
        await downloads.fail_attempt(current, error_code="failed", now_ms=3)

        # 其他 attempt 的完成意图尚未消费（result_consumed IS NULL）：认领必须失败。
        assert not await repo.claim_orphan_delete(
            content_id,
            now_ms=4,
            lease_owner="content-deletion",
            lease_ttl_ms=1000,
            exclude_attempt_id=current,
        )
        # 其他 attempt 退出完成意图后：认领恢复。
        await uow.connection.execute(
            text("UPDATE download_attempts SET completed_content_id = NULL WHERE id = :id"),
            {"id": other},
        )
        assert await repo.claim_orphan_delete(
            content_id,
            now_ms=5,
            lease_owner="content-deletion",
            lease_ttl_ms=1000,
            exclude_attempt_id=current,
        )


async def _seed_live_subscription(database: SQLiteDatabase, user_id: int, display_name: str) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "INSERT INTO download_sources (kind, resource_key, payload_json, options_json, display_name, created_at_ms)"
                " VALUES ('http', :key, '{}', '{}', :name, 1)"
            ),
            {"key": f"key-{display_name}", "name": display_name},
        )
        source_id = (await uow.connection.execute(text("SELECT id FROM download_sources WHERE resource_key = :key"), {"key": f"key-{display_name}"})).scalar_one()
        await uow.connection.execute(
            text(
                "INSERT INTO download_attempts (source_id, resource_key, gid, status, submission_state, completed_length, physical_reserved_bytes, created_at_ms, updated_at_ms)"
                " VALUES (:sid, :key, :gid, 'active', 'submitted', 0, 0, 1, 1)"
            ),
            {"sid": source_id, "key": f"key-{display_name}", "gid": f"gid-{display_name}"},
        )
        attempt_id = (await uow.connection.execute(text("SELECT id FROM download_attempts WHERE gid = :gid"), {"gid": f"gid-{display_name}"})).scalar_one()
        await uow.connection.execute(
            text(
                "INSERT INTO task_subscriptions (attempt_id, user_id, status, reserved_bytes, display_name, created_at_ms, updated_at_ms)"
                " VALUES (:aid, :uid, 'active', 0, :name, 1, 1)"
            ),
            {"aid": attempt_id, "uid": user_id, "name": display_name},
        )


# --- 回归（G2）：改名撞上同用户 live 订阅名被拒绝；与当前名相同是幂等成功。 ---
async def test_rename_user_file_live_subscription_guard_and_idempotent_same_name(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database)
    content_id = await object_id(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        file_id = await repo.add_user_file(
            user_id=user_id, content_id=content_id, display_name="keep.bin", now_ms=1
        )
    await _seed_live_subscription(database, user_id, "busy.bin")
    await _seed_live_subscription(database, user_id, "keep.bin")

    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        with pytest.raises(DomainError) as caught:
            await repo.rename_user_file(user_id=user_id, file_id=file_id, new_name="busy.bin")
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
        # 与当前名相同：幂等成功，不被自身 live 订阅误判为冲突。
        await repo.rename_user_file(user_id=user_id, file_id=file_id, new_name="keep.bin")
        assert (await repo.get_user_file(user_id=user_id, file_id=file_id)).display_name == "keep.bin"
